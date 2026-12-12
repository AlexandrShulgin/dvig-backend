from datetime import date

from django.db.models import (
    Q,
    Max,
    Min,
    Case,
    When,
    Count,
    Value,
    Exists,
    OuterRef,
    Prefetch,
    FloatField,
    prefetch_related_objects,
)
from django.shortcuts import get_object_or_404
from django.contrib.postgres.search import SearchRank, SearchQuery, SearchVector

from constance import config

from common.api import cache_response
from geo.models import City
from seller.models import Seller, SellerTag
from seller.services import annotate_seller_storefront_stats

from .models import (
    Brand,
    Picture,
    Product,
    Category,
    PartType,
    Attribute,
    ProductStock,
    AttributeChoice,
    ProductAnalogue,
    CategoryAttribute,
    ProductAttributeValue,
    ProductVehicleFitment,
    ProductRelationTypeChoices,
)
from .schemas import (
    BrandSchema,
    ProductSchema,
    CategorySchema,
    PartTypeSchema,
    ProductPageSchema,
    CatalogFacetsSchema,
    CatalogSuggestSchema,
    CategoryAttributeSchema,
    ProductCollectionsSchema,
    ProductStockOptionSchema,
    ProductVehicleFitmentSchema,
)
from .showcase import city_offers_subtitle, CategoryShowcaseSchema, default_category_showcase
from .pagination import RelevanceCursorPagination
from .availability import city_stocks, stock_offers, with_city_offer, get_catalog_city, attach_selected_offers
from .installation import INSTALLATION_POSITION_CHOICES

from ninja import Query
from ninja_extra import http_get, api_controller
from ninja.errors import HttpError
from ninja.decorators import decorate_view
from ninja.pagination import CursorPagination


# Курсорные пагинаторы для разных сортировок списка товаров.
# Создаются один раз и используются только на чтение (потокобезопасно):
# курсор позиционируется по первому полю ordering, ties разрешаются offset-ом.
PRODUCT_LIST_PAGE_SIZE = 20
PRODUCT_LIST_MAX_PAGE_SIZE = 100
CATALOG_REFERENCE_CACHE_TTL = 60 * 60 * 8
CATALOG_AVAILABILITY_CACHE_TTL = 60 * 15
CATALOG_FACETS_CACHE_TTL = 60
_PRODUCT_SORT_PAGINATORS = {
    'new': CursorPagination(
        ordering=('-id',), page_size=PRODUCT_LIST_PAGE_SIZE, max_page_size=PRODUCT_LIST_MAX_PAGE_SIZE
    ),
    '-new': CursorPagination(
        ordering=('id',), page_size=PRODUCT_LIST_PAGE_SIZE, max_page_size=PRODUCT_LIST_MAX_PAGE_SIZE
    ),
    'price': CursorPagination(
        ordering=('min_price', 'id'), page_size=PRODUCT_LIST_PAGE_SIZE, max_page_size=PRODUCT_LIST_MAX_PAGE_SIZE
    ),
    '-price': CursorPagination(
        ordering=('-min_price', 'id'), page_size=PRODUCT_LIST_PAGE_SIZE, max_page_size=PRODUCT_LIST_MAX_PAGE_SIZE
    ),
}
_PRODUCT_SEARCH_SORT_ORDERINGS = {
    'relevance': ('-rank', '-id'),
    'new': ('-id',),
    'price': ('min_price', 'id'),
    '-price': ('-min_price', 'id'),
}
_PRODUCT_SEARCH_SORT_PAGINATORS = {
    sort: (RelevanceCursorPagination if sort == 'relevance' else CursorPagination)(
        ordering=ordering,
        page_size=PRODUCT_LIST_PAGE_SIZE,
        max_page_size=PRODUCT_LIST_MAX_PAGE_SIZE,
    )
    for sort, ordering in _PRODUCT_SEARCH_SORT_ORDERINGS.items()
}
_CITY_PRICE_PAGINATORS = {
    key: CursorPagination(
        ordering=(f'{prefix}offer_price', 'id'),
        page_size=PRODUCT_LIST_PAGE_SIZE,
        max_page_size=PRODUCT_LIST_MAX_PAGE_SIZE,
    )
    for key, prefix in [('price', ''), ('-price', '-')]
}
_PRICE_SORTS = {'price', '-price'}
_PRODUCT_SEARCH_ATTRIBUTES_QUERY = Query(None)


@api_controller('catalog', tags=['catalog', 'category'])
class CatalogCategoryController:
    """Категорий"""

    @staticmethod
    def _normalize_search_query(query: str) -> str:
        return ' '.join(str(query).split())

    @classmethod
    def _apply_postgres_search(cls, queryset, query: str, *, vector_fields: list[str], fallback_fields: list[str]):
        """Применяет полнотекстовый поиск PostgreSQL с fallback по icontains"""

        normalized_query = cls._normalize_search_query(query)
        if len(normalized_query) < 2:
            return queryset.annotate(rank=Value(0.0, output_field=FloatField())).none()

        fallback = Q()
        for field in fallback_fields:
            fallback |= Q(**{f'{field}__icontains': normalized_query})

        search_vector = SearchVector(*vector_fields, config='russian')
        search_query = SearchQuery(normalized_query, search_type='websearch', config='russian')

        return queryset.annotate(rank=SearchRank(search_vector, search_query)).filter(Q(rank__gt=0) | fallback)

    def _get_json_categories(self, category: Category | None = None):
        """Возвращает дерево активных категорий.

        Дерево собирается по префиксам path (treebeard MP_Node) одним лёгким
        запросом вместо dump_bulk: тот сериализует все поля и не фильтрует
        is_active. Ветка под неактивным узлом не попадает в ответ целиком.
        На каждом уровне товарные категории идут после разделов с сохранением ручного порядка внутри групп
        """

        queryset = Category.objects.filter(is_active=True)
        if category is not None:
            queryset = queryset.filter(path__startswith=category.path)

        steplen = Category.steplen
        attached: dict[str, dict] = {}  # path -> узел, попавший в дерево
        roots: list[dict] = []
        sibling_groups: list[list[dict]] = [roots]
        product_category_ids: set[int] = set()

        # Сортировка по path даёт родителей раньше детей; siblings идут в порядке
        # ручного перемещения в дереве, как и в dump_bulk.
        for node in queryset.only('id', 'path', 'depth', 'name', 'slug', 'node_type', 'icon', 'image').order_by('path'):
            item = {
                'id': node.id,
                'name': node.name,
                'slug': node.slug,
                'icon_url': node.icon_url,
                'image_url': node.image_url,
                'children': [],
            }

            is_root = node.path == category.path if category is not None else node.depth == 1
            if is_root:
                roots.append(item)
            else:
                parent = attached.get(node.path[:-steplen])
                if parent is None:  # Родитель неактивен — пропускаем всю ветку
                    continue
                parent['children'].append(item)

            attached[node.path] = item
            sibling_groups.append(item['children'])
            if node.node_type == 'product':
                product_category_ids.add(node.id)

        for siblings in sibling_groups:
            siblings.sort(key=lambda item: item['id'] in product_category_ids)
        return roots

    @http_get(path='category-showcase', response=CategoryShowcaseSchema, summary='Настройки блока категорий витрины')
    def get_category_showcase(self, request, city_id: int | None = None):
        """Возвращает оформление витрины и число товаров в городе из параметра, сессии или профиля"""

        showcase = default_category_showcase()
        cities = City.objects.filter(is_active=True).only('name', 'name_loct')
        if city_id is not None:
            city = get_object_or_404(cities, pk=city_id)
        else:
            try:
                session_city_id = int(request.session.get('city_id') or 0)
            except TypeError, ValueError:
                session_city_id = 0
            city = cities.filter(pk=session_city_id).first() if session_city_id else None
            if city is None and (profile_city_id := getattr(request.user, 'city_id', None)):
                city = cities.filter(pk=profile_city_id).first()

        if city is not None:
            showcase['subtitle'], showcase['offers_count_pending'] = city_offers_subtitle(city)
        return showcase

    @http_get(path='categories', response=list[CategorySchema], summary='Дерево или поиск категорий')
    @decorate_view(cache_response(CATALOG_REFERENCE_CACHE_TTL))
    def get_categories(self, query: str | None = None):
        """Полное дерево активных категорий каталога.

        Ответ — массив корневых категорий `{id, name, slug, children[]}`,
        children рекурсивно той же формы. Неактивные категории не возвращаются
        вместе со всей своей веткой. Кеш 8 часов, принудительное обновление — `?refresh=1`.

        С `query` возвращает плоский список совпадений без children. Минимум 2
        значимых символа; сортировка по релевантности, затем по имени.
        """
        if not (query := self._normalize_search_query(query or '')):
            return self._get_json_categories()

        return self._apply_postgres_search(
            queryset=Category.objects.filter(is_active=True),
            query=query,
            vector_fields=['name', 'slug'],
            fallback_fields=['name', 'slug'],
        ).order_by('-rank', 'name')

    @http_get(path='category/{category_id}/', response=CategorySchema, summary='Получить категорию по ID')
    @decorate_view(cache_response(CATALOG_REFERENCE_CACHE_TTL))
    def get_category(self, category_id: int):
        """Категория по ID с полным поддеревом children.

        Для неактивной категории вернёт `{id, name, slug, children: []}` без поддерева.
        Кеш 8 часов.
        """

        category = get_object_or_404(Category, id=category_id)
        tree = self._get_json_categories(category=category)
        if tree:
            return tree[0]
        return {
            'id': category.id,
            'name': category.name,
            'slug': category.slug,
            'icon_url': category.icon_url,
            'image_url': category.image_url,
            'children': [],
        }

    @staticmethod
    def _category_attribute_payload(category: Category):
        category_attributes = (
            CategoryAttribute.objects.filter(
                category=category,
                attribute__is_active=True,
                attribute__is_global=False,
            )
            .select_related('category', 'attribute', 'attribute__unit')
            .prefetch_related(Prefetch('attribute__choices', queryset=AttributeChoice.objects.order_by('sort_order')))
        )
        available_attributes = [
            {
                'id': category_attribute.id,
                'category': category_attribute.category,
                'attribute': category_attribute.attribute,
                'is_required_in_category': category_attribute.is_required_in_category,
                'sort_order': category_attribute.sort_order,
            }
            for category_attribute in category_attributes
        ]

        global_attributes = (
            Attribute.objects.filter(is_active=True, is_global=True)
            .select_related('unit')
            .prefetch_related(Prefetch('choices', queryset=AttributeChoice.objects.order_by('sort_order')))
        )
        available_attributes.extend(
            {
                'id': None,  # Это верно, так и должно быть
                'category': category,
                'attribute': attribute,
                'is_required_in_category': attribute.is_required,
                'sort_order': attribute.sort_order,
            }
            for attribute in global_attributes
        )
        return sorted(
            available_attributes,
            key=lambda item: (item['sort_order'], item['attribute'].sort_order, item['attribute'].name),
        )

    @http_get(
        path='categories/{category_id}/attributes',
        response=list[CategoryAttributeSchema],
        summary='Получить характеристики категории для фильтров и карточки товара',
    )
    @decorate_view(cache_response(CATALOG_REFERENCE_CACHE_TTL))
    def get_category_attributes(self, category_id: int):
        """Атрибуты категории — для построения фильтров и характеристик в карточке товара.

        Возвращает атрибуты, привязанные к категории, плюс глобальные
        (`attribute.is_global=true`, действуют во всех категориях).

        - `id` — id связки категория↔атрибут; у глобальных атрибутов он `null`;
        - для фильтрации товаров используйте `attribute.id` в формате
          `attribute=<attribute.id>:<значение>` (список товаров, поиск, фасеты);
        - у enum-атрибутов значением фильтра является id варианта из `attribute.choices`;
        - `is_required_in_category` и `sort_order` — для порядка и валидации на фронте.

        Кеш 8 часов. 404 — категория не найдена или неактивна.
        """
        category = get_object_or_404(Category, id=category_id, is_active=True)
        return self._category_attribute_payload(category)


@api_controller('catalog', tags=['catalog', 'brand'])
class CatalogBrandController:
    """Бренды"""

    @staticmethod
    def _brands_queryset(category_id: int | None = None, query: str | None = None):
        """Бренды активных товаров, опционально ограниченные категорией и её потомками"""

        products = Product.objects.filter(brand_id=OuterRef('pk'), is_active=True)

        if category_id is not None:
            # Category — treebeard MP_Node (path/depth), полей tree_id/lft/rght (MPTT) у неё нет.
            # Потомки выбираются так же, как в остальных контроллерах каталога.
            category = get_object_or_404(Category, id=category_id, is_active=True)
            category_ids = category.get_descendants(include_self=True).values_list('id', flat=True)
            products = products.filter(category_id__in=category_ids)

        brands = Brand.objects.filter(is_active=True).filter(Exists(products))
        if query := ' '.join((query or '').split()):
            brands = brands.filter(name__icontains=query)
        return brands.order_by('name')

    @http_get(path='brands', response=list[BrandSchema], summary='Список брендов с активными товарами')
    @decorate_view(cache_response(CATALOG_AVAILABILITY_CACHE_TTL))
    def get_brands(self, category_id: int | None = None, query: str | None = None):
        """Бренды, у которых есть активные товары.

        `category_id` ограничивает выборку категорией и всеми её потомками.
        Сортировка по имени. Кеш 8 часов.
        """

        return self._brands_queryset(category_id=category_id, query=query)

    @http_get(path='brands/{brand_id}', response=BrandSchema, summary='Получить бренд по ID')
    @decorate_view(cache_response(CATALOG_AVAILABILITY_CACHE_TTL))
    def get_brand(self, brand_id: int):
        """Возвращает активный бренд с активными товарами"""

        return get_object_or_404(self._brands_queryset(), id=brand_id)


@api_controller('catalog', tags=['catalog', 'part_type'])
class UsedPartsPartTypeController:
    """Типы запчастей"""

    @staticmethod
    def _base_queryset():
        """Базовый queryset активных типов запчастей"""
        return PartType.objects.select_related('category').filter(
            category__isnull=False, category__is_active=True, is_active=True
        )

    @staticmethod
    def _with_popularity_order(queryset):
        """Сортировка по количеству активных товаров и имени"""
        return queryset.annotate(
            products_count=Count('products', filter=Q(products__is_active=True), distinct=True)
        ).order_by('-products_count', 'name')

    def _apply_category_filter(self, queryset, category_id: int | None):
        """Фильтрация queryset по категории и её потомкам"""
        if not category_id:
            return queryset

        category = get_object_or_404(Category, id=category_id, is_active=True)
        descendants = category.get_descendants(include_self=True).values_list('id', flat=True)
        return queryset.filter(category_id__in=descendants)

    @staticmethod
    def _search_queryset(queryset, query: str):
        """Полнотекстовый поиск по типам запчастей для PostgreSQL"""

        return CatalogCategoryController._apply_postgres_search(
            queryset=queryset,
            query=query,
            vector_fields=['name', 'slug'],
            fallback_fields=['name', 'slug'],
        )

    @http_get(
        path='part_types',
        response=list[PartTypeSchema],
        summary='Список или поиск типов запчастей',
    )
    @decorate_view(cache_response(CATALOG_AVAILABILITY_CACHE_TTL))
    def get_part_types(self, category_id: int | None = None, query: str | None = None):
        """Типы запчастей, отсортированные по популярности (количеству активных товаров).

        `category_id` ограничивает категорией и её потомками. В ответе
        `products_count` и категория типа. Кеш 15 минут.

        С `query` выполняется поиск по названию (минимум 2 символа) и возвращается
        до 50 результатов по релевантности без дорогого подсчёта всех товаров.
        """
        queryset = self._base_queryset()
        queryset = self._apply_category_filter(queryset=queryset, category_id=category_id)
        if query := CatalogCategoryController._normalize_search_query(query or ''):
            return self._search_queryset(queryset=queryset, query=query).order_by('-rank', 'name')[
                : config.CATALOG_PART_TYPE_SEARCH_LIMIT
            ]
        return self._with_popularity_order(queryset)

    @http_get(path='part_types/{part_type_id}/', response=PartTypeSchema, summary='Получение типа запчасти по ID')
    @decorate_view(cache_response(CATALOG_REFERENCE_CACHE_TTL))
    def get_part_type(self, part_type_id: int):
        """Тип запчасти по ID вместе с его категорией. Кеш 8 часов."""
        return get_object_or_404(PartType.objects.select_related('category'), id=part_type_id)


@api_controller('catalog', tags=['catalog', 'product'])
class ProductController:
    """Товары и совместимость товаров с автомобилями"""

    @staticmethod
    def _attribute_value_queryset():
        return (
            ProductAttributeValue.objects.select_related('attribute', 'attribute__unit', 'value_choice')
            .prefetch_related(Prefetch('attribute__choices', queryset=AttributeChoice.objects.order_by('sort_order')))
            .order_by('attribute__sort_order', 'attribute__name')
        )

    @staticmethod
    def _vehicle_fitment_queryset():
        return (
            ProductVehicleFitment.objects.filter(is_active=True)
            .select_related(
                'generation',
                'generation__model',
                'generation__model__mark',
                'body',
                'body__body_type',
                'engine',
                'modification',
                'complectation',
            )
            .order_by(
                'generation__model__mark__name',
                'generation__model__name',
                'generation__number',
                'body__code',
                'engine__code',
                'id',
            )
        )

    @staticmethod
    def _stock_item_queryset():
        return ProductStock.objects.available().select_related(
            'warehouse',
            'warehouse__seller_branch__city',
            # CityShortSchema.full_name вызывает City.__str__, которому нужен
            # region.name. Без этой связи каждая строка остатка создавала
            # отдельный запрос к geo_region при сериализации списка товаров.
            'warehouse__seller_branch__city__region',
        )

    @staticmethod
    def _analogue_queryset():
        return (
            ProductAnalogue.objects.filter(is_active=True, analogue__is_active=True)
            .select_related('analogue', 'analogue__brand')
            .order_by('analogue__brand__name', 'analogue__sku')
        )

    @classmethod
    def _product_queryset(cls):
        return (
            Product.objects.filter(is_active=True)
            .select_related('brand', 'category', 'part_type', 'part_type__category')
            .prefetch_related(
                Prefetch(
                    'seller',
                    queryset=annotate_seller_storefront_stats(Seller.objects.all()).prefetch_related(
                        'images',
                        Prefetch(
                            'tags',
                            queryset=SellerTag.objects.filter(is_active=True).order_by('name'),
                            to_attr='public_tags',
                        ),
                    ),
                ),
                Prefetch('attribute_values', queryset=cls._attribute_value_queryset()),
                Prefetch('vehicle_fitments', queryset=cls._vehicle_fitment_queryset()),
                Prefetch('stock_items', queryset=cls._stock_item_queryset()),
                Prefetch('analogue_entries', queryset=cls._analogue_queryset(), to_attr='analogues'),
                Prefetch(
                    'pictures',
                    queryset=Picture.objects.order_by('sort_order', 'id'),
                    to_attr='prefetched_pictures',
                ),
            )
        )

    @classmethod
    def _product_list_queryset(cls, *, city=None, quantity=1):
        """Лёгкая выборка для списков и поиска: без тяжёлых prefetch'ей полной карточки.

        Использует материализованные min_price и in_stock, подтягивает фото товара.
        """
        queryset = (
            Product.objects.filter(is_active=True)
            .select_related('seller', 'brand')
            .prefetch_related(
                Prefetch('stock_items', queryset=cls._stock_item_queryset()),
                Prefetch(
                    'pictures',
                    queryset=Picture.objects.order_by('sort_order', 'id'),
                    to_attr='prefetched_pictures',
                ),
            )
        )
        return with_city_offer(queryset, city=city, quantity=quantity)

    @staticmethod
    def _apply_category_filter(queryset, category_id: int | None):
        if not category_id:
            return queryset

        category = get_object_or_404(Category, id=category_id, is_active=True)
        category_ids = category.get_descendants(include_self=True).values_list('id', flat=True)
        return queryset.filter(category_id__in=category_ids)

    @staticmethod
    def _apply_vehicle_filters(
        queryset,
        generation_id: int | None,
        body_id: int | None,
        engine_id: int | None,
        modification_id: int | None,
        complectation_id: int | None,
        mark_id: int | None = None,
        model_id: int | None = None,
    ):
        fitments = ProductVehicleFitment.objects.filter(product=OuterRef('pk'), is_active=True)
        if mark_id:
            fitments = fitments.filter(generation__model__mark_id=mark_id)
        if model_id:
            fitments = fitments.filter(generation__model_id=model_id)
        if generation_id:
            fitments = fitments.filter(generation_id=generation_id)

        exact_fitments = fitments
        selected = {
            'body_id': body_id,
            'engine_id': engine_id,
            'modification_id': modification_id,
            'complectation_id': complectation_id,
        }
        has_details = any(selected.values())
        for field, value in selected.items():
            if value:
                exact_fitments = exact_fitments.filter(**{field: value})

        if any((mark_id, model_id, generation_id, *selected.values())):
            if has_details:
                generation_only = fitments.filter(
                    body__isnull=True, engine__isnull=True, modification__isnull=True, complectation__isnull=True
                )
                vehicle_constraints = {}
                if body_id:
                    vehicle_constraints['generation__stages__modifications__body_id'] = body_id
                if engine_id:
                    vehicle_constraints['generation__stages__modifications__engine_id'] = engine_id
                if modification_id:
                    vehicle_constraints['generation__stages__modifications__id'] = modification_id
                if complectation_id:
                    vehicle_constraints['generation__stages__modifications__complectations__id'] = complectation_id
                generation_only = generation_only.filter(**vehicle_constraints)
                queryset = queryset.filter(Q(Exists(exact_fitments)) | Q(Exists(generation_only))).annotate(
                    vehicle_fitment_requires_check=Case(
                        When(Exists(exact_fitments), then=Value(False)),
                        default=Value(True),
                    )
                )
            else:
                queryset = queryset.filter(Exists(fitments))
        return queryset

    @staticmethod
    def _apply_attribute_filter(queryset, raw_filter: str):
        """Фильтрует товары по атрибуту в формате `<attribute_id>:<значение>`

        Для enum-атрибута значением выступает id варианта (AttributeChoice).
        Неизвестный, неактивный, нефильтруемый атрибут либо значение,
        несовместимое с типом данных, дают пустую выборку
        """
        raw_attribute_id, separator, raw_value = raw_filter.partition(':')
        if not separator:
            return queryset.none()

        try:
            attribute = Attribute.objects.get(id=int(raw_attribute_id), is_active=True, is_filterable=True)
        except Attribute.DoesNotExist, ValueError:
            return queryset.none()

        filter_kwargs = {'attribute_id': attribute.id}
        match attribute.data_type:
            case 'enum':
                try:
                    filter_kwargs['value_choice_id'] = int(raw_value)
                except ValueError:
                    return queryset.none()
            case 'string':
                filter_kwargs['value_string__iexact'] = raw_value
            case 'integer':
                try:
                    filter_kwargs['value_integer'] = int(raw_value)
                except ValueError:
                    return queryset.none()
            case 'float':
                try:
                    filter_kwargs['value_float'] = float(raw_value)
                except ValueError:
                    return queryset.none()
            case 'boolean':
                filter_kwargs['value_boolean'] = raw_value.lower() in {'1', 'true', 'yes'}
            case 'date':
                try:
                    filter_kwargs['value_date'] = date.fromisoformat(raw_value)
                except ValueError:
                    return queryset.none()
            case _:
                return queryset.none()

        values = ProductAttributeValue.objects.filter(product=OuterRef('pk'), **filter_kwargs)
        return queryset.filter(Exists(values))

    @staticmethod
    def _apply_in_stock_filter(queryset):
        """Оставляет только товары с ненулевым активным остатком на активных складах."""
        if 'offer_price' in queryset.query.annotations:
            return queryset.filter(has_city_offer=True)
        return queryset.filter(in_stock=True)

    @staticmethod
    def _apply_has_photos_filter(queryset, has_photos: bool | None):
        if has_photos is None:
            return queryset

        pictures = Picture.objects.filter(product_id=OuterRef('pk'))
        return queryset.filter(Exists(pictures) if has_photos else ~Exists(pictures))

    @staticmethod
    def _apply_condition_filters(queryset, is_used, is_original):
        if is_used is not None:
            queryset = queryset.filter(is_used=is_used)
        if is_original is not None:
            queryset = queryset.filter(is_original=is_original)
        return queryset

    @http_get(
        path='products',
        response=ProductPageSchema,
        summary='Список товаров: курсорная пагинация, сортировка и фильтры',
    )
    def get_products(
        self,
        request,
        category_id: int | None = None,
        part_type_id: int | None = None,
        brand_id: int | None = None,
        seller_id: int | None = None,
        in_stock: bool | None = None,
        has_photos: bool | None = None,
        is_used: bool | None = None,
        is_original: bool | None = None,
        price_min: int | None = None,
        price_max: int | None = None,
        sort: str = 'new',
        cursor: str | None = None,
        page_size: int | None = None,
        mark_id: int | None = None,
        model_id: int | None = None,
        generation_id: int | None = None,
        body_id: int | None = None,
        engine_id: int | None = None,
        modification_id: int | None = None,
        complectation_id: int | None = None,
        city_id: int | None = None,
        quantity: int = 1,
        include_count: bool = True,
    ):
        """Список товаров: лёгкая схема карточки, курсорная пагинация.

        **Пагинация**: ответ `{results[], count, next, previous}` — next/previous это готовые
        ссылки; переходите по ним или извлекайте параметр `cursor`. page_size до 100 (по умолчанию 20).

        **Схема товара** (лёгкая): id, name, slug, sku, oem, oem_codes, brand, seller, category_id,
        part_type_id, `min_price` (минимальная цена по складам с остатком; null — нет
        в наличии), `in_stock`, `stock_items[]` (город, количество и цена по складам),
        `images[]` (полные CDN URL в порядке приоритета). Полная карточка —
        `GET catalog/products/{id}`.

        `count` — общее количество подходящих товаров до применения курсора.
        При `include_count=false` возвращается `null`, а переходы по курсору работают как обычно.
        При подборе по кузову или двигателю `vehicle_fitment_requires_check=true` означает,
        что применимость подтверждена только для поколения и требует проверки.
        `false` означает точное совпадение, `null` — уточняющий фильтр не задан.
        `is_used=true/false` — Б/У / новые; `is_original=true/false` — оригинал / аналог.
        Без параметра фильтр не применяется; неизвестное происхождение не считается аналогом.

        **Фильтры**: category_id (включая всех потомков), part_type_id, brand_id (производитель запчасти),
        seller_id, in_stock=true, has_photos=true/false, price_min/price_max (по min_price), подбор по авто —
        mark_id (марка авто) / model_id / generation_id / body_id / engine_id / modification_id / complectation_id,
        по атрибутам — повторяющийся `attribute=<attribute_id>:<значение>`
        (для enum-атрибута значение — id варианта, см. categories/{id}/attributes).

        `city_id` включает выбор предложения: сначала город пользователя, затем ближайший
        город с доступным самовывозом в той же стране. `quantity` — нужное количество.
        `selected_offer` содержит склад, цену, количество, город наличия и город получения.
        С городом `min_price`, фильтры и сортировка используют выбранную цену;
        `global_min_price` остаётся минимальной ценой по всем складам.

        **Сортировки** `sort`: new (по умолчанию, сначала новые), price, -price.
        Доступные значения фильтров и счётчики — `GET catalog/facets` с теми же параметрами.
        """
        city = get_catalog_city(city_id, quantity)
        price_field = 'offer_price' if city else 'min_price'
        queryset = self._product_list_queryset(city=city, quantity=quantity)
        queryset = self._apply_category_filter(queryset, category_id)

        if part_type_id:
            queryset = queryset.filter(part_type_id=part_type_id)
        if brand_id:
            queryset = queryset.filter(brand_id=brand_id)
        if seller_id:
            queryset = queryset.filter(seller_id=seller_id)
        if in_stock:
            queryset = self._apply_in_stock_filter(queryset)

        queryset = self._apply_has_photos_filter(queryset, has_photos)
        queryset = self._apply_condition_filters(queryset, is_used, is_original)

        queryset = self._apply_vehicle_filters(
            queryset=queryset,
            mark_id=mark_id,
            model_id=model_id,
            generation_id=generation_id,
            body_id=body_id,
            engine_id=engine_id,
            modification_id=modification_id,
            complectation_id=complectation_id,
        )

        for raw_filter in request.GET.getlist('attribute'):
            queryset = self._apply_attribute_filter(queryset=queryset, raw_filter=raw_filter)

        # min_price уже аннотирован в _product_list_queryset
        if price_min is not None:
            queryset = (self._apply_in_stock_filter(queryset) if city else queryset).filter(
                **{f'{price_field}__gte': price_min}
            )
        if price_max is not None:
            queryset = (self._apply_in_stock_filter(queryset) if city else queryset).filter(
                **{f'{price_field}__lte': price_max}
            )

        sort_key = sort if sort in _PRODUCT_SORT_PAGINATORS else 'new'
        if sort_key in _PRICE_SORTS:
            queryset = self._apply_in_stock_filter(queryset) if city else queryset.filter(min_price__isnull=False)

        paginator = _PRODUCT_SORT_PAGINATORS[sort_key]
        count = queryset.count() if include_count else None
        if city and sort_key in _PRICE_SORTS:
            paginator = _CITY_PRICE_PAGINATORS[sort_key]
        page = paginator.paginate_queryset(queryset, paginator.Input(cursor=cursor, page_size=page_size), request)
        page['results'] = attach_selected_offers(page['results'], city=city, quantity=quantity)
        return {**page, 'count': count}

    @http_get(path='products/search', response=ProductPageSchema, summary='Поиск товаров')
    def search_products(
        self,
        request,
        query: str,
        category_id: int | None = None,
        part_type_id: int | None = None,
        seller_id: int | None = None,
        in_stock: bool | None = None,
        has_photos: bool | None = None,
        is_used: bool | None = None,
        is_original: bool | None = None,
        price_min: int | None = None,
        price_max: int | None = None,
        sort: str = 'relevance',
        cursor: str | None = None,
        page_size: int | None = None,
        attribute: list[str] | None = _PRODUCT_SEARCH_ATTRIBUTES_QUERY,
        city_id: int | None = None,
        quantity: int = 1,
    ):
        """Поиск товаров: полнотекстовый (русская морфология) + точный по артикулу и OEM.

        **Ранжирование** (sort=relevance, по умолчанию): точное совпадение артикула
        выше точного совпадения OEM, оба выше текстовой релевантности. Если ничего
        не найдено — автоматический fallback на похожесть названия (терпит опечатки).
        Минимум 2 символа, иначе пустая выдача.

        Составной запрос с распознанным брендом также ищется целиком с русской морфологией.
        Дефисы и слеши в кодах допускаются. Запасной поиск сохраняет распознанный бренд;
        для составных запросов с кодами и явных поисковых операторов он отключён.

        **Пагинация** курсорная: ответ `{results[], count, next, previous}` — готовый
        По ссылкам `next`/`previous` переходите целиком или извлекайте из них параметр `cursor`. Размер страницы
        задаётся через `page_size`, максимум 100.

        **Схема товара** — та же лёгкая карточка, что в списке товаров.
        `count` — количество совпадений до применения курсора.
        `is_used` и `is_original` — фильтры состояния и происхождения (true/false).

        **Фильтры** те же, что в списке: category_id, part_type_id, seller_id,
        in_stock, has_photos, price_min/price_max, attribute=<attribute_id>:<значение>.
        **Сортировки** `sort`: relevance (по умолчанию), new, price, -price.

        Для автокомплита в поисковой строке используйте `GET catalog/products/suggest`
        """

        city = get_catalog_city(city_id, quantity)
        price_field = 'offer_price' if city else 'min_price'
        normalized_query = ' '.join(str(query).split())
        if len(normalized_query) < 2:
            return {'results': [], 'count': 0, 'next': None, 'previous': None}

        def apply_filters(queryset):
            if category_id:
                queryset = self._apply_category_filter(queryset, category_id)
            if part_type_id:
                queryset = queryset.filter(part_type_id=part_type_id)
            if seller_id:
                queryset = queryset.filter(seller_id=seller_id)
            if in_stock:
                queryset = self._apply_in_stock_filter(queryset)

            queryset = self._apply_has_photos_filter(queryset, has_photos)
            queryset = self._apply_condition_filters(queryset, is_used, is_original)

            for raw_filter in attribute or []:
                queryset = self._apply_attribute_filter(queryset=queryset, raw_filter=raw_filter)

            # min_price уже аннотирован в _product_list_queryset
            if price_min is not None:
                queryset = (self._apply_in_stock_filter(queryset) if city else queryset).filter(
                    **{f'{price_field}__gte': price_min}
                )
            if price_max is not None:
                queryset = (self._apply_in_stock_filter(queryset) if city else queryset).filter(
                    **{f'{price_field}__lte': price_max}
                )

            return queryset

        from .search import product_search_querysets

        primary, fallback = product_search_querysets(
            self._product_list_queryset(city=city, quantity=quantity), normalized_query
        )
        # Применяем фильтры до проверки fallback. Сортировка по цене позже
        # исключает товары без цены, но не подменяет точное совпадение похожим.
        queryset = apply_filters(primary)
        count = queryset.count()
        if not count and fallback is not None:
            queryset = apply_filters(fallback)
            count = None

        sort_key = sort if sort in _PRODUCT_SEARCH_SORT_PAGINATORS else 'relevance'
        if sort_key in _PRICE_SORTS:
            queryset = self._apply_in_stock_filter(queryset) if city else queryset.filter(min_price__isnull=False)
            count = None

        paginator = (
            _CITY_PRICE_PAGINATORS[sort_key]
            if city and sort_key in _PRICE_SORTS
            else _PRODUCT_SEARCH_SORT_PAGINATORS[sort_key]
        )
        if count is None:
            count = queryset.count()
        page = paginator.paginate_queryset(queryset, paginator.Input(cursor=cursor, page_size=page_size), request)
        page['results'] = attach_selected_offers(page['results'], city=city, quantity=quantity)
        return {**page, 'count': count}

    @http_get(
        path='products/suggest',
        response=CatalogSuggestSchema,
        summary='Подсказки поиска (автокомплит)',
    )
    def get_suggest(self, request, query: str, seller_id: int | None = None):
        """Подсказки автокомплита для поисковой строки.

        Ответ: `{suggestions[], products[], categories[], part_types[], brands[]}` —
        до 10 записей каждого типа. Токены запроса могут совпадать с разными
        полями товара: названием, типом, категорией, брендом, артикулом или OEM.
        `seller_id` ограничивает все
        подсказки ассортиментом одного магазина. Минимум 2 символа. Ответ не кешируется.
        Рекомендуется debounce ~300 мс на фронте
        """

        from .oem import oem_partial_filter
        from .models import normalize_product_sku
        from .search import _code_filter, match_search_brand, suggest_entity_matches

        normalized_query = ' '.join(str(query).split())
        if len(normalized_query) < 2:
            return {'suggestions': [], 'products': [], 'categories': [], 'part_types': [], 'brands': []}

        products_queryset = Product.objects.filter(is_active=True).only(
            'id', 'name', 'slug', 'sku', 'created_at', 'updated_at', 'category_id', 'part_type_id', 'brand__name'
        )
        if seller_id:
            products_queryset = products_queryset.filter(seller_id=seller_id)
        base_products = products_queryset

        product_query = normalized_query
        brand_match = match_search_brand(normalized_query, autocomplete=True)
        if brand_match:
            # В ветке по ID бренда достаточно совпадения оставшихся слов.
            start, end, brand_ids = brand_match
            products_queryset = products_queryset.filter(brand_id__in=brand_ids)
            product_query = ' '.join((normalized_query[:start] + ' ' + normalized_query[end:]).split())

        tokens = product_query.split()
        normalized_sku = normalize_product_sku(product_query)
        sku_query = len(tokens) == 1 and any(character.isdigit() for character in product_query)
        category_base = Category.objects.filter(is_active=True)
        part_type_base = PartType.objects.filter(is_active=True, category__is_active=True)
        remaining_filter = Q()
        if sku_query:
            product_filter = Q(sku_normalized__startswith=normalized_sku) | oem_partial_filter(product_query)
            product_filter |= _code_filter(product_query)
        else:
            product_filter = Q()
            for position, token in enumerate(tokens):
                matches = [
                    Q(name__icontains=token),
                    Q(brand_id__in=Brand.objects.filter(name__icontains=token)),
                    oem_partial_filter(token),
                    Q(category_id__in=suggest_entity_matches(category_base, token)),
                    Q(part_type_id__in=suggest_entity_matches(part_type_base, token, aliases=True)),
                    Q(search_vector=SearchQuery(token, search_type='plain', config='russian')),
                ]
                token_sku = normalize_product_sku(token)
                if token_sku:
                    matches.append(Q(sku_normalized__startswith=token_sku))
                    if any(char.isdigit() for char in token):
                        matches.append(_code_filter(token))
                if len(tokens) == 1 and len(token) >= 3:
                    # Для одного слова отдельные ветви сохраняют быстрый поиск по триграммным индексам.
                    first, *others = (products_queryset.filter(match).order_by().values('pk') for match in matches)
                    token_filter = Q(pk__in=first.union(*others))
                else:
                    # Для нескольких слов избегаем повторных проходов по товарам на каждое поле.
                    token_filter = Q()
                    for match in matches:
                        token_filter |= match
                product_filter &= token_filter
                if position:
                    remaining_filter &= token_filter

            if len(tokens) > 1:
                product_filter |= Q(search_vector=SearchQuery(product_query, search_type='plain', config='russian'))

        matching_products = products_queryset.filter(product_filter)
        search_full_text = bool(brand_match and tokens)
        if search_full_text:
            full_query = SearchQuery(normalized_query, search_type='plain', config='russian')
            brand_matches = matching_products.order_by().values('pk')
            matching_ids = brand_matches.union(
                base_products.filter(search_vector=full_query).order_by().values('pk'),
                base_products.filter(name__icontains=normalized_query).order_by().values('pk'),
            )
            matching_products = base_products.filter(pk__in=matching_ids)
        first_token = (tokens or normalized_query.split())[0]
        products = []
        if tokens and not sku_query and not search_full_text:
            # Полный набор rank=0 уже определяет top-N, остальные поля читать не нужно.
            products = list(
                products_queryset.filter(remaining_filter, name__istartswith=first_token)
                .select_related('brand')
                .order_by('-in_stock', 'name', 'id')[: config.CATALOG_SUGGEST_LIMIT]
            )
        if len(products) < config.CATALOG_SUGGEST_LIMIT:
            products = list(
                matching_products.select_related('brand')
                .annotate(
                    suggest_rank=Case(
                        When(name__istartswith=normalized_query, then=-1 if search_full_text else 0),
                        When(name__istartswith=first_token, then=0),
                        When(part_type__name__iexact=first_token, then=1),
                        When(category__name__iexact=first_token, then=2),
                        default=3,
                    )
                )
                .order_by('suggest_rank', '-in_stock', 'name', 'id')[: config.CATALOG_SUGGEST_LIMIT]
            )

        matching_category_ids = {product.category_id for product in products}
        matching_part_type_ids = {product.part_type_id for product in products}
        matching_brand_ids = {product.brand_id for product in products if product.brand_id}

        # Без seller_id дополняем справочники прямыми совпадениями, даже если
        # подходящий товар не вошёл в первые подсказки.
        categories_queryset = category_base.filter(pk__in=matching_category_ids)
        part_types_queryset = part_type_base.filter(pk__in=matching_part_type_ids)
        brand_filter = Q(id__in=matching_brand_ids)
        if not seller_id:
            categories_queryset = suggest_entity_matches(
                category_base, normalized_query, related_ids=matching_category_ids
            )
            part_types_queryset = suggest_entity_matches(
                part_type_base, normalized_query, aliases=True, related_ids=matching_part_type_ids
            )
            brand_filter |= Q(name__icontains=normalized_query)
            if brand_match:
                brand_filter |= Q(id__in=brand_ids)

        brands_queryset = Brand.objects.filter(is_active=True).filter(brand_filter)

        entity_rank = Case(
            When(name__iexact=first_token, then=0),
            When(name__istartswith=first_token, then=1),
            default=2,
        )
        categories = list(categories_queryset.order_by(entity_rank, 'name')[: config.CATALOG_SUGGEST_LIMIT])
        part_types = list(
            part_types_queryset.select_related('category').order_by(entity_rank, 'name')[: config.CATALOG_SUGGEST_LIMIT]
        )
        brands = list(brands_queryset.order_by(entity_rank, 'name')[: config.CATALOG_SUGGEST_LIMIT])
        suggestions = self._suggestion_phrases(normalized_query, categories, part_types, brands)
        if brand_match:
            canonical = [
                normalized_query[:start] + brand.name + normalized_query[end:]
                for brand in brands
                if brand.pk in brand_ids
            ]
            suggestions = list({value.casefold(): value for value in [*suggestions, *canonical]}.values())[
                : config.CATALOG_SUGGEST_LIMIT
            ]

        return {
            'suggestions': suggestions,
            'products': products,
            'categories': categories,
            'part_types': part_types,
            'brands': brands,
        }

    def _suggestion_phrases(self, query, *groups):
        normalized_query = query.casefold()
        prefix, _, last_token = query.rpartition(' ')
        tokens = sorted(normalized_query.split(), key=len, reverse=True)
        suggestions = []
        for item in (item for group in groups for item in group):
            name = item.name
            normalized_name = name.casefold()
            if normalized_name.startswith(normalized_query) or (
                len(tokens) > 1 and self._matches_word_prefixes(tokens, normalized_name)
            ):
                suggestion = name
            elif normalized_name.startswith(last_token.casefold()):
                suggestion = f'{prefix} {name}'.strip()
            else:
                continue
            if suggestion.casefold() not in {value.casefold() for value in suggestions}:
                suggestions.append(suggestion)
            if len(suggestions) == config.CATALOG_SUGGEST_LIMIT:
                break
        return suggestions

    @staticmethod
    def _matches_word_prefixes(tokens, name):
        words = name.split()
        for token in tokens:
            for index, word in enumerate(words):
                if word.startswith(token):
                    words.pop(index)
                    break
            else:
                return False
        return True

    @http_get(path='products/{product_id}', response=ProductSchema, summary='Получить товар по ID')
    def get_product(self, request, product_id: int, city_id: int | None = None, quantity: int = 1):
        """Полная карточка товара.

        Включает: images (полные CDN URL в порядке приоритета), attribute_values
        (характеристики с типами и единицами измерения), vehicle_fitments
        (совместимость с авто), stock_items (активные остатки со складом,
        городом и координатами), analogues (аналоги и кроссы с типом связи),
        installation_positions (стороны установки), paired_products (парные детали со сторонами установки).

        Для выбора склада/цены перед добавлением в корзину используйте
        `GET catalog/products/{id}/stocks` — там сортировка по близости к городу.
        404 — товар не найден или неактивен.
        """
        city = get_catalog_city(city_id, quantity)
        product = get_object_or_404(
            with_city_offer(self._product_queryset(), city=city, quantity=quantity), id=product_id
        )
        paired_products = [
            relation.analogue
            for relation in product.analogues
            if relation.relation_type == ProductRelationTypeChoices.PAIR
        ]
        prefetch_related_objects(
            paired_products,
            Prefetch(
                'attribute_values',
                queryset=ProductAttributeValue.objects.filter(
                    attribute__name__in=INSTALLATION_POSITION_CHOICES
                ).select_related('attribute', 'value_choice'),
                to_attr='installation_position_values',
            ),
        )
        attach_selected_offers([product], city=city, quantity=quantity)

        from core.services.shopping import record_recently_viewed

        record_recently_viewed(request, product=product)
        return product

    @http_get(
        path='products/{product_id}/collections',
        response=ProductCollectionsSchema,
        summary='Подборки для карточки товара',
    )
    def get_product_collections(self, request, product_id: int, city_id: int | None = None, quantity: int = 1):
        """Сопутствующие товары, аналоги и последние покупки пользователя"""

        city = get_catalog_city(city_id, quantity)
        get_object_or_404(Product, id=product_id, is_active=True)
        relations = ProductAnalogue.objects.filter(product_id=product_id, is_active=True, analogue__is_active=True)
        available_products = self._apply_in_stock_filter(
            self._product_list_queryset(city=city, quantity=quantity).filter(seller__is_active=True)
        )
        may_need = list(
            available_products.filter(
                id__in=relations.filter(relation_type=ProductRelationTypeChoices.RELATED).values('analogue_id')
            ).order_by('-id')[: config.CATALOG_PRODUCT_COLLECTION_LIMIT]
        )
        more_options = list(
            available_products.filter(
                id__in=relations.filter(
                    relation_type__in=(ProductRelationTypeChoices.CROSS, ProductRelationTypeChoices.REPLACE)
                ).values('analogue_id')
            ).order_by('-id')[: config.CATALOG_PRODUCT_COLLECTION_LIMIT]
        )

        you_bought = []
        if request.user.is_authenticated:
            from core.services.shopping import purchased_products_queryset

            bought = with_city_offer(
                purchased_products_queryset(request.user).filter(is_active=True, seller__is_active=True, in_stock=True),
                city=city,
                quantity=quantity,
            )
            if city:
                bought = self._apply_in_stock_filter(bought)
            you_bought = list(bought[: config.CATALOG_PRODUCT_COLLECTION_LIMIT])

        for products in (may_need, more_options, you_bought):
            attach_selected_offers(products, city=city, quantity=quantity)
        return {'may_need': may_need, 'more_options': more_options, 'you_bought': you_bought}

    @http_get(
        path='products/{product_id}/vehicle_fitments',
        response=list[ProductVehicleFitmentSchema],
        summary='Получить совместимость товара с автомобилями',
    )
    def get_product_vehicle_fitments(self, product_id: int):
        """Совместимость товара с автомобилями.

        Отсортирована по марке → модели → поколению → кузову → двигателю.
        Справочник авто для фильтров подбора — эндпоинты `vehicle/*`.
        """
        get_object_or_404(Product, id=product_id, is_active=True)
        return self._vehicle_fitment_queryset().filter(product_id=product_id)

    @http_get(
        path='products/{product_id}/stocks',
        response=list[ProductStockOptionSchema],
        summary='Получить доступные остатки товара по складам',
    )
    def get_product_stocks(
        self,
        product_id: int,
        city_id: int | None = None,
        quantity: int = 1,
        offset: int = 0,
        limit: int = 20,
    ):
        """Доступные остатки товара по складам — выбор варианта для добавления в корзину.

        Возвращает до 20 вариантов `{stock_item_id, warehouse_id, warehouse_name,
        price, available_qty, distance_km}`. Именно `stock_item_id` передаётся
        в `POST user/cart/items` — позиция корзины привязана к складу и цене.

        С `city_id` варианты отсортированы по близости склада к городу
        (`distance_km`), с приоритетом своего города и только при доступном самовывозе.
        Город склада, город получения и точки выдачи возвращаются отдельно.
        Без города `distance_km = null`. `quantity` скрывает
        склады, где доступный остаток меньше запрошенного количества.
        """

        from .services import get_available_stocks_for_product

        product = get_object_or_404(Product, id=product_id, is_active=True)

        city = get_catalog_city(city_id, quantity)

        if offset < 0 or not 1 <= limit <= 100:
            raise HttpError(422, 'offset >= 0, limit от 1 до 100')
        stocks = (
            city_stocks(city=city, quantity=quantity).filter(product=product)
            if city
            else get_available_stocks_for_product(product, quantity=quantity)
        )
        if city:
            from django.db.models.functions import Coalesce
            from django.contrib.gis.db.models.functions import Distance

            stocks = stocks.annotate(
                distance=Distance(
                    Coalesce('warehouse__seller_branch__city__location', 'warehouse__location'),
                    city.location,
                )
            )
        stocks = list(
            stocks.select_related(
                'product',
                'warehouse__seller_branch__seller',
                'warehouse__seller_branch__city__region',
            )[offset : offset + limit]
        )
        offers = stock_offers(stocks, city=city) if city else {}

        return [
            {
                'stock_item_id': stock.pk,
                'warehouse_id': stock.warehouse_id,
                'warehouse_name': str(stock.warehouse),
                'seller_id': product.seller_id,
                'supplier_code': stock.warehouse.supplier_code,
                'warehouse_type': stock.warehouse.warehouse_type,
                'price': stock.price,
                'old_price': stock.old_price,
                'available_qty': stock.available_qty,
                'distance_km': None,
                'created_at': stock.created_at,
                'updated_at': stock.updated_at,
                **offers.get(stock.pk, {}),
            }
            for stock in stocks
        ]

    @classmethod
    def _facets_base_queryset(
        cls,
        *,
        city=None,
        quantity=1,
        category_id=None,
        part_type_id=None,
        seller_id=None,
        in_stock=None,
        has_photos=None,
        is_used=None,
        is_original=None,
        mark_id=None,
        model_id=None,
        generation_id=None,
        body_id=None,
        engine_id=None,
        modification_id=None,
        complectation_id=None,
    ):
        """Базовая выборка активных товаров с применёнными фильтрами для подсчёта фасетов"""
        queryset = with_city_offer(Product.objects.filter(is_active=True), city=city, quantity=quantity)
        queryset = cls._apply_category_filter(queryset, category_id)
        if part_type_id:
            queryset = queryset.filter(part_type_id=part_type_id)
        if seller_id:
            queryset = queryset.filter(seller_id=seller_id)
        if in_stock:
            queryset = cls._apply_in_stock_filter(queryset)

        queryset = cls._apply_has_photos_filter(queryset, has_photos)
        queryset = cls._apply_condition_filters(queryset, is_used, is_original)

        return cls._apply_vehicle_filters(
            queryset=queryset,
            mark_id=mark_id,
            model_id=model_id,
            generation_id=generation_id,
            body_id=body_id,
            engine_id=engine_id,
            modification_id=modification_id,
            complectation_id=complectation_id,
        )

    @classmethod
    def _attribute_facets(cls, build_base, category_id, attribute_filters):
        """Считает значения фильтруемых enum-атрибутов категории с количеством товаров в выборке.

        build_base(exclude_attribute_id) — билдер выборки, исключающий фильтр
        по самому атрибуту (self-excluding), чтобы значения одного атрибута
        не схлопывались до уже выбранного
        """
        if not category_id:
            return []

        category_attribute_ids = CategoryAttribute.objects.filter(
            category_id=category_id,
            attribute__is_active=True,
            attribute__is_filterable=True,
            attribute__is_global=False,
        ).values_list('attribute_id', flat=True)
        global_attribute_ids = Attribute.objects.filter(is_active=True, is_filterable=True, is_global=True).values_list(
            'id', flat=True
        )

        attributes = list(
            Attribute.objects.filter(
                id__in=set(category_attribute_ids) | set(global_attribute_ids),
                data_type='enum',
            )
            .select_related('unit')
            .prefetch_related(Prefetch('choices', queryset=AttributeChoice.objects.order_by('sort_order')))
            .order_by('sort_order', 'name')
        )

        selected_ids = {raw.partition(':')[0] for raw in attribute_filters}
        common_ids = [attribute.id for attribute in attributes if str(attribute.id) not in selected_ids]
        groups = [(common_ids, None)] if common_ids else []
        groups.extend(
            ([attribute.id], str(attribute.id)) for attribute in attributes if str(attribute.id) in selected_ids
        )
        values_by_attribute = {}
        for attribute_ids, exclude_id in groups:
            base = build_base(exclude_attribute_id=exclude_id)
            value_rows = (
                ProductAttributeValue.objects.filter(
                    product__in=base, attribute_id__in=attribute_ids, value_choice__isnull=False
                )
                .values('attribute_id', 'value_choice_id', 'value_choice__value')
                # Пара (product, attribute) уникальна, IN-подзапрос не размножает строки.
                .annotate(count=Count('product_id'))
                .order_by('value_choice__value')
            )
            for row in value_rows:
                values_by_attribute.setdefault(row['attribute_id'], []).append(
                    {'value': row['value_choice__value'], 'choice_id': row['value_choice_id'], 'count': row['count']}
                )
        facets = []
        for attribute in attributes:
            values = values_by_attribute.get(attribute.id, [])
            if values:
                facets.append({'attribute': attribute, 'values': values})
        return facets

    @classmethod
    def _facets_payload(
        cls,
        *,
        attribute_filters: list[str] | None = None,
        brand_id: int | None = None,
        seller_id: int | None = None,
        price_min: int | None = None,
        price_max: int | None = None,
        part_type_id: int | None = None,
        **filters,
    ):
        """Считает self-excluding фасеты: каждый фасет учитывает все фильтры выборки, кроме собственного.

        Бренды считаются без фильтра по бренду, типы запчастей — без part_type,
        диапазон цен — без price_min/max, каждый enum-атрибут — без самого себя.
        Так счётчики остаются честными после применения любых фильтров
        """
        attribute_filters = attribute_filters or []
        price_field = 'offer_price' if filters.get('city') else 'min_price'
        category_id = filters.get('category_id')
        base_queryset = cls._facets_base_queryset(seller_id=seller_id, **filters)

        def build(
            *,
            exclude_brand: bool = False,
            exclude_part_type: bool = False,
            exclude_price: bool = False,
            exclude_attribute_id: str | None = None,
        ):
            """Собирает выборку фасета с исключением его собственного фильтра"""
            queryset = base_queryset

            if part_type_id and not exclude_part_type:
                queryset = queryset.filter(part_type_id=part_type_id)
            if brand_id and not exclude_brand:
                queryset = queryset.filter(brand_id=brand_id)

            for raw_filter in attribute_filters:
                if exclude_attribute_id is not None and raw_filter.partition(':')[0] == exclude_attribute_id:
                    continue
                queryset = cls._apply_attribute_filter(queryset=queryset, raw_filter=raw_filter)

            if not exclude_price and (price_min is not None or price_max is not None):
                if filters.get('city'):
                    queryset = cls._apply_in_stock_filter(queryset)
                if price_min is not None:
                    queryset = queryset.filter(**{f'{price_field}__gte': price_min})
                if price_max is not None:
                    queryset = queryset.filter(**{f'{price_field}__lte': price_max})

            # Все fan-out фильтры выше реализованы через EXISTS, поэтому JOIN,
            # размножающих строки Product, здесь нет и DISTINCT не требуется.
            return queryset

        brand_rows = (
            build(exclude_brand=True)
            .filter(brand__isnull=False, brand__is_active=True)
            .values('brand_id', 'brand__name', 'brand__slug')
            .annotate(count=Count('id'))
            .order_by('brand__name')
        )
        brands = [
            {'id': row['brand_id'], 'name': row['brand__name'], 'slug': row['brand__slug'], 'count': row['count']}
            for row in brand_rows
        ]

        part_type_rows = (
            build(exclude_part_type=True)
            .values('part_type_id', 'part_type__name', 'part_type__slug')
            .annotate(count=Count('id'))
            .order_by('part_type__name')
        )
        part_types = [
            {
                'id': row['part_type_id'],
                'name': row['part_type__name'],
                'slug': row['part_type__slug'],
                'count': row['count'],
            }
            for row in part_type_rows
        ]

        # min_price уже синхронизирован триггерами с доступными остатками.
        # Агрегация по Product исключает повторный JOIN к ProductStock/Warehouse
        # и сохраняет ту же семантику: NULL означает отсутствие доступного склада.
        price_base = build(exclude_price=True)
        if filters.get('city'):
            price_base = cls._apply_in_stock_filter(price_base)
        price_bounds = price_base.aggregate(min=Min(price_field), max=Max(price_field))

        def build_for_attribute(exclude_attribute_id: str | None):
            return build(exclude_attribute_id=exclude_attribute_id)

        return {
            'brands': brands,
            'part_types': part_types,
            'price': {'min': price_bounds['min'], 'max': price_bounds['max']},
            'attributes': cls._attribute_facets(build_for_attribute, category_id, attribute_filters),
        }

    @http_get(
        path='facets',
        response=CatalogFacetsSchema,
        summary='Доступные фильтры (фасеты) для выборки товаров',
    )
    @decorate_view(cache_response(CATALOG_FACETS_CACHE_TTL, stampede_protection=True))
    def get_facets(
        self,
        request,
        category_id: int | None = None,
        part_type_id: int | None = None,
        brand_id: int | None = None,
        seller_id: int | None = None,
        in_stock: bool | None = None,
        has_photos: bool | None = None,
        is_used: bool | None = None,
        is_original: bool | None = None,
        price_min: int | None = None,
        price_max: int | None = None,
        mark_id: int | None = None,
        model_id: int | None = None,
        generation_id: int | None = None,
        body_id: int | None = None,
        engine_id: int | None = None,
        modification_id: int | None = None,
        complectation_id: int | None = None,
        city_id: int | None = None,
        quantity: int = 1,
    ):
        """Фасеты — доступные значения фильтров для текущей выборки товаров, с количеством.

        Передавайте сюда **те же параметры**, что и в список товаров (включая
        `seller_id` для витрины одного магазина и повторяющийся
        `attribute=<attribute_id>:<значение>`), и перерисовывайте
        фильтры на каждое изменение.

        Также учитываются `is_used` и `is_original` (true/false).

        Счётчики self-excluding: каждый фасет учитывает все применённые фильтры,
        кроме собственного, — поэтому варианты уже выбранного фильтра не исчезают.

        Ответ: `brands[]` и `part_types[]` `{id, name, slug, count}`,
        `price {min, max}` по складам с остатком, `attributes[]` — enum-атрибуты
        категории со значениями `{value, choice_id, count}`, где choice_id —
        значение для `attribute=<attribute.id>:<choice_id>`. attributes
        заполняются только при указанном category_id. Кеш 60 сек.
        """
        city = get_catalog_city(city_id, quantity)
        return self._facets_payload(
            city=city,
            quantity=quantity,
            attribute_filters=request.GET.getlist('attribute'),
            brand_id=brand_id,
            seller_id=seller_id,
            price_min=price_min,
            price_max=price_max,
            part_type_id=part_type_id,
            category_id=category_id,
            in_stock=in_stock,
            has_photos=has_photos,
            is_used=is_used,
            is_original=is_original,
            mark_id=mark_id,
            model_id=model_id,
            generation_id=generation_id,
            body_id=body_id,
            engine_id=engine_id,
            modification_id=modification_id,
            complectation_id=complectation_id,
        )
