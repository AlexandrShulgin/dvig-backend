from django.urls import reverse
from django.contrib import admin, messages
from django.utils.html import format_html

from common.admin import (
    related_count,
    SYSTEM_FIELDS,
    BaseModelAdmin,
    SYSTEM_FIELDSET,
    ImportExportMixin,
    ReadOnlyModelAdmin,
    RelatedObjectNotEmptyFilter,
    EditableIntegrationFieldsMixin,
    ReadOnlyTabularInlineModelAdmin,
)
from catalog.models import AttributeChoice
from suppliers.common.admin import (
    SupplierBrandAdmin,
    SupplierWarehouseAdmin,
    WarehouseNotEmptyFilter,
    CatalogBrandNotEmptyFilter,
)

from .models import (
    RSMark,
    RSBrand,
    RSCross,
    RSModel,
    RSStock,
    RSCarType,
    RSProduct,
    RSWarehouse,
    RSMarketGroup,
    RSCharacteristic,
    RSCharacteristicKey,
    RSCharacteristicValueMapping,
)

from unfold.admin import TabularInline
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


class RosskoIntegrationFieldsAdminMixin(EditableIntegrationFieldsMixin):
    extra_readonly_fields = SYSTEM_FIELDS

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        readonly_fields.extend(getattr(self, 'extra_readonly_fields', ()))
        return list(dict.fromkeys(readonly_fields))


class CatalogProductNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Загружен в каталог'
    parameter_name = 'catalog_product_not_empty'
    field_name = 'product'


class PartTypeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть тип запчасти'
    parameter_name = 'part_type_not_empty'
    field_name = 'part_type'


class PublishableProductFilter(admin.SimpleListFilter):
    title = 'Доступен к публикации'
    parameter_name = 'publishable'

    def lookups(self, request, model_admin):
        return ('yes', 'Да'), ('no', 'Нет')

    def queryset(self, request, queryset):
        if self.value() not in {'yes', 'no'}:
            return queryset

        from .etl import MISSING_API_CARD_FILTER
        from .publisher import get_publishable_products_queryset

        product_ids = get_publishable_products_queryset().exclude(MISSING_API_CARD_FILTER).order_by().values('pk')
        if self.value() == 'yes':
            return queryset.filter(pk__in=product_ids)
        return queryset.exclude(pk__in=product_ids)


class ProductImagesFilter(admin.SimpleListFilter):
    title = 'Есть фото для публикации'
    parameter_name = 'has_image_urls'

    def lookups(self, request, model_admin):
        return ('yes', 'Да'), ('no', 'Нет')

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.exclude(image_urls=[])
        if self.value() == 'no':
            return queryset.filter(image_urls=[])
        return queryset


class RSStockByProductInline(ReadOnlyTabularInlineModelAdmin):
    model = RSStock
    fields = (
        'warehouse',
        'catalog_warehouse',
        'base_price',
        'original_price',
        'inventory',
        'delivery_interval',
        'shipment_multiplicity',
        'is_active',
        'updated_at',
    )
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('warehouse', 'warehouse__warehouse')

    @admin.display(description='Склад каталога', ordering='warehouse__warehouse__name')
    def catalog_warehouse(self, obj: RSStock):
        return obj.warehouse.warehouse if obj.warehouse_id and obj.warehouse.warehouse_id else None


class RSCrossByProductInline(ReadOnlyTabularInlineModelAdmin):
    model = RSCross
    fk_name = 'source_product'
    fields = ('section', 'cross_type', 'product', 'brand', 'article', 'name', 'stock_count', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('product', 'product__brand')

    @admin.display(description='Бренд', ordering='product__brand__name')
    def brand(self, obj: RSCross):
        return obj.product.brand

    @admin.display(description='Артикул', ordering='product__article')
    def article(self, obj: RSCross):
        return obj.product.article

    @admin.display(description='Название', ordering='product__name')
    def name(self, obj: RSCross):
        return obj.product.name

    @admin.display(description='Остатков')
    def stock_count(self, obj: RSCross):
        return RSStock.objects.filter(product_id=obj.product_id).count()


class RSCharacteristicByProductInline(ReadOnlyTabularInlineModelAdmin):
    model = RSCharacteristic
    fields = ('key', 'catalog_attribute', 'value', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('key', 'key__attribute')

    @admin.display(description='Атрибут каталога', ordering='key__attribute__name')
    def catalog_attribute(self, obj: RSCharacteristic):
        return obj.key.attribute if obj.key_id and obj.key.attribute_id else None


class RSCarTypeByProductInline(ReadOnlyTabularInlineModelAdmin):
    model = RSCarType
    fields = ('mark', 'model', 'begin_date', 'engines', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('model', 'model__mark')

    @admin.display(description='Марка', ordering='model__mark__name')
    def mark(self, obj: RSCarType):
        return obj.model.mark if obj.model_id else None


class RSProductByMarketGroupInline(ReadOnlyTabularInlineModelAdmin):
    model = RSProduct
    verbose_name = 'Товар'
    verbose_name_plural = 'Товары этого типа'
    fields = ('id', 'brand', 'article', 'name', 'unit', 'product')
    readonly_fields = fields
    show_change_link = True
    per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('brand', 'unit', 'product')


@admin.register(RSWarehouse)
class RSWarehouseAdmin(SupplierWarehouseAdmin, ImportExportMixin):
    stock_model = RSStock
    list_display = ('id', 'name', 'code', 'warehouse', 'stock_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'code', 'warehouse__name', 'warehouse__seller_branch__seller__name')
    fieldsets = (
        ('Склад Rossko', {'fields': (('name', 'code'), 'warehouse')}),
        ('Сводка', {'fields': ('stock_count',)}),
        SYSTEM_FIELDSET,
    )


@admin.register(RSBrand)
class RSBrandAdmin(SupplierBrandAdmin, ImportExportMixin):
    product_model = RSProduct
    list_display = ('id', 'name', 'brand', 'product_count', 'has_image', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'description', 'brand__name')
    fieldsets = (
        ('Бренд Rossko', {'fields': ('name', 'description', 'image')}),
        ('Связь с каталогом', {'fields': ('brand',)}),
        ('Сводка', {'fields': ('product_count',)}),
        SYSTEM_FIELDSET,
    )

    @admin.display(description='Есть логотип', boolean=True, ordering='image')
    def has_image(self, obj: RSBrand) -> bool:
        return bool(obj.image)


@admin.register(RSMarketGroup)
class RSMarketGroupAdmin(RosskoIntegrationFieldsAdminMixin, BaseModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'catalog_category', 'product_count')
    list_display = (
        'id',
        'name',
        'external_id',
        'part_type',
        'catalog_category',
        'product_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        PartTypeNotEmptyFilter,
        ('part_type', AutocompleteSelectMultipleFilter),
        ('part_type__category', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('part_type', 'part_type__category')
    autocomplete_fields = ('part_type',)
    list_editable = ('part_type',)
    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'name',
        '=external_id',
        'part_type__name',
        'part_type__slug',
        'part_type__category__name',
        'part_type__category__slug',
    )
    fieldsets = (
        ('Тип запчасти Rossko', {'fields': ('name', 'external_id')}),
        ('Связь с каталогом', {'fields': ('part_type', 'catalog_category')}),
        ('Сводка', {'fields': ('product_count',)}),
        SYSTEM_FIELDSET,
    )
    inlines = (RSProductByMarketGroupInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(product_total=related_count(RSProduct, 'market_group_id'))
        )

    @admin.display(description='Категория каталога', ordering='part_type__category__name')
    def catalog_category(self, obj: RSMarketGroup):
        return obj.part_type.category if obj.part_type_id else None

    @admin.display(description='Товаров', ordering='product_total')
    def product_count(self, obj: RSMarketGroup):
        return getattr(obj, 'product_total', 0)


@admin.register(RSProduct)
class RSProductAdmin(RosskoIntegrationFieldsAdminMixin, ReadOnlyModelAdmin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'stock_count', 'cross_count', 'image_count')
    list_display = (
        'id',
        'brand',
        'article',
        'guid',
        'name',
        'market_group',
        'unit',
        'stock_count',
        'cross_count',
        'image_count',
        'has_catalog_product',
        'product',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id', 'name')
    list_filter = (
        PublishableProductFilter,
        ('brand', AutocompleteSelectMultipleFilter),
        CatalogProductNotEmptyFilter,
        ProductImagesFilter,
        'has_cars_applicability',
        'is_original',
        'is_active',
    )
    list_select_related = (
        'brand',
        'brand__brand',
        'market_group',
        'unit',
        'product',
        'product__brand',
        'product__seller',
    )
    autocomplete_fields = ('brand', 'product')
    list_editable = ('product',)
    date_hierarchy = 'created_at'
    search_fields = ('=article', '=oem_number', '=vendor_code', 'brand__name', 'name')
    fieldsets = (
        ('Товар Rossko', {'fields': (('brand', 'article'), 'guid', 'name', 'description')}),
        ('Классификация', {'fields': (('market_group', 'unit'), 'shipment_multiplicity')}),
        (
            'Excel',
            {
                'classes': ('collapse',),
                'fields': (
                    ('catalog_number', 'oem_number'),
                    ('vendor_code', 'tnved'),
                    ('okpd2', 'is_honest_mark'),
                    'weight_volume',
                    'applicability',
                    'eac_certificate_number',
                    'fgis_link',
                ),
            },
        ),
        (
            'API',
            {
                'classes': ('collapse',),
                'fields': (
                    ('has_images', 'has_cars_applicability'),
                    ('is_original', 'price_calculated'),
                    'synthetic_groups',
                    'brand_catalog_link',
                    'yandex_link',
                    'characteristics',
                    'facts',
                    'raw_crosses',
                ),
            },
        ),
        ('Связь с каталогом', {'fields': ('product',)}),
        ('Фото', {'classes': ('collapse',), 'fields': ('image_count', 'image_urls')}),
        ('Сводка', {'fields': (('stock_count', 'cross_count'),)}),
        SYSTEM_FIELDSET,
    )
    inlines = (
        RSStockByProductInline,
        RSCrossByProductInline,
        RSCharacteristicByProductInline,
        RSCarTypeByProductInline,
    )
    actions = ('publish_selected_to_catalog',)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                stock_total=related_count(RSStock, 'product_id'),
                cross_total=related_count(RSCross, 'source_product_id'),
            )
        )

    @admin.display(description='В каталоге', boolean=True, ordering='product_id')
    def has_catalog_product(self, obj: RSProduct) -> bool:
        return obj.product_id is not None

    @admin.display(description='Остатков', ordering='stock_total')
    def stock_count(self, obj: RSProduct):
        return getattr(obj, 'stock_total', 0)

    @admin.display(description='Кроссов', ordering='cross_total')
    def cross_count(self, obj: RSProduct):
        return getattr(obj, 'cross_total', 0)

    @admin.display(description='Фото')
    def image_count(self, obj: RSProduct):
        return len(obj.image_urls or [])

    @admin.action(description='Опубликовать выбранные в каталог')
    def publish_selected_to_catalog(self, request, queryset):
        """Ставит в очередь ETL публикации выбранных товаров Rossko в каталог."""

        from etl.tasks import run_registered_etl

        from .etl import RosskoCatalogPublishETL

        if not RosskoCatalogPublishETL.has_run_permission(request.user):
            self.message_user(request, 'Недостаточно прав для публикации Rossko', level=messages.ERROR)
            return

        product_ids = list(queryset.values_list('id', flat=True))
        if not product_ids:
            self.message_user(request, 'Не выбрано ни одного товара', level=messages.WARNING)
            return

        parameters = {'product_ids': product_ids}
        wrapper = RosskoCatalogPublishETL()
        etl_run = wrapper.create_etl_run(
            queued_by=request.user,
            run_parameters={'wrapper_kwargs': {}, 'parameters': parameters},
        )
        async_result = run_registered_etl.delay(
            etl_id=etl_run.pk,
            slug=RosskoCatalogPublishETL.__name__,
            wrapper_kwargs={},
            parameters=parameters,
        )
        etl_run.celery_task_id = async_result.id
        etl_run.save(update_fields=['celery_task_id', 'updated_at'])

        etl_url = reverse('admin:etl_etl_change', args=(etl_run.pk,))
        self.message_user(
            request,
            format_html(
                'Публикация {} товаров Rossko поставлена в очередь: <a href="{}">ETL #{}</a>',
                len(product_ids),
                etl_url,
                etl_run.pk,
            ),
            level=messages.SUCCESS,
        )


@admin.register(RSStock)
class RSStockAdmin(ReadOnlyModelAdmin):
    list_display = (
        'id',
        'product',
        'warehouse',
        'base_price',
        'original_price',
        'inventory',
        'delivery_interval',
        'shipment_multiplicity',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        ('product__brand', AutocompleteSelectMultipleFilter),
        'is_approximate_delivery_interval',
        'is_avia',
        'is_active',
    )
    list_select_related = ('product', 'product__brand', 'warehouse', 'warehouse__warehouse')
    autocomplete_fields = ('product', 'warehouse')
    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'product__guid',
        'product__article',
        'product__name',
        'product__brand__name',
        'warehouse__name',
        'warehouse__code',
    )
    readonly_fields = (*SYSTEM_FIELDS, 'catalog_warehouse')
    fieldsets = (
        ('Остаток Rossko', {'fields': ('product', ('warehouse', 'catalog_warehouse'))}),
        (
            'Цена и наличие',
            {
                'fields': (
                    ('base_price', 'original_price', 'parterra_price'),
                    ('inventory', 'delivery_interval', 'shipment_multiplicity'),
                )
            },
        ),
        (
            'Флаги',
            {
                'fields': (
                    ('is_broken', 'is_approximate_delivery_interval'),
                    ('is_avia', 'is_local_delivery'),
                    ('is_main', 'show_like_rossko'),
                )
            },
        ),
        ('Тариф', {'fields': (('tariff_delivery_start', 'tariff_delivery_end'),)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Склад каталога', ordering='warehouse__warehouse__name')
    def catalog_warehouse(self, obj: RSStock):
        return obj.warehouse.warehouse if obj.warehouse_id and obj.warehouse.warehouse_id else None


@admin.register(RSCross)
class RSCrossAdmin(ReadOnlyModelAdmin):
    list_display = (
        'id',
        'source_product',
        'product',
        'section',
        'cross_type',
        'is_pair',
        'is_original',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('source_product', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        ('product__brand', AutocompleteSelectMultipleFilter),
        'section',
        'cross_type',
        'is_pair',
        'is_original',
        'is_active',
    )
    list_select_related = ('source_product', 'source_product__brand', 'product', 'product__brand')
    autocomplete_fields = ('source_product', 'product')
    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'source_product__guid',
        'source_product__article',
        'source_product__brand__name',
        'product__guid',
        'product__article',
        'product__brand__name',
    )
    readonly_fields = (*SYSTEM_FIELDS, 'raw_data')
    fieldsets = (
        ('Связь', {'fields': (('source_product', 'product'), ('section', 'cross_type'), 'pair_guid')}),
        ('Флаги', {'fields': (('with_remark', 'is_pair'), ('is_tuning', 'is_original'))}),
        ('Сырые данные', {'classes': ('collapse',), 'fields': ('raw_data',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)


class RSCharacteristicValueMappingInline(TabularInline):
    model = RSCharacteristicValueMapping
    verbose_name = 'Маппинг значения'
    verbose_name_plural = 'Маппинги значений'
    fields = ('source_value', 'source_value_normalized', 'attribute_choice', 'is_active', 'updated_at')
    readonly_fields = ('source_value_normalized', 'updated_at')
    autocomplete_fields = ('attribute_choice',)
    extra = 0
    show_change_link = True
    _parent_obj: RSCharacteristicKey | None = None

    def get_formset(self, request, obj=None, **kwargs):
        self._parent_obj = obj
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        # Показываем только варианты значений целевого атрибута выбранного типа характеристики
        if db_field.name == 'attribute_choice':
            queryset = AttributeChoice.objects.select_related('attribute')
            if self._parent_obj and self._parent_obj.attribute_id:
                queryset = queryset.filter(attribute_id=self._parent_obj.attribute_id)
            kwargs['queryset'] = queryset

        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class CharacteristicAttributeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть атрибут каталога'
    parameter_name = 'attribute_not_empty'
    field_name = 'attribute'


@admin.register(RSCharacteristicKey)
class RSCharacteristicKeyAdmin(RosskoIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'value_count', 'mapping_count')
    list_display = (
        'id',
        'name',
        'attribute',
        'conversion_function',
        'value_count',
        'mapping_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        CharacteristicAttributeNotEmptyFilter,
        ('attribute', AutocompleteSelectMultipleFilter),
        'conversion_function',
        'is_active',
    )
    list_select_related = ('attribute',)
    autocomplete_fields = ('attribute',)
    list_editable = ('attribute', 'conversion_function')
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'attribute__name')
    fieldsets = (
        ('Характеристика Rossko', {'fields': ('name',)}),
        ('Связь с каталогом', {'fields': ('attribute', 'conversion_function')}),
        ('Сводка', {'fields': (('value_count', 'mapping_count'),)}),
        SYSTEM_FIELDSET,
    )
    inlines = (RSCharacteristicValueMappingInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                value_total=related_count(RSCharacteristic, 'key_id'),
                mapping_total=related_count(RSCharacteristicValueMapping, 'key_id'),
            )
        )

    @admin.display(description='Значений', ordering='value_total')
    def value_count(self, obj: RSCharacteristicKey):
        return getattr(obj, 'value_total', 0)

    @admin.display(description='Маппингов', ordering='mapping_total')
    def mapping_count(self, obj: RSCharacteristicKey):
        return getattr(obj, 'mapping_total', 0)


@admin.register(RSCharacteristicValueMapping)
class RSCharacteristicValueMappingAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'key',
        'catalog_attribute',
        'source_value',
        'source_value_normalized',
        'attribute_choice',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id', 'source_value')
    list_filter = (
        ('key', AutocompleteSelectMultipleFilter),
        ('key__attribute', AutocompleteSelectMultipleFilter),
        ('attribute_choice', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('key', 'key__attribute', 'attribute_choice', 'attribute_choice__attribute')
    autocomplete_fields = ('key', 'attribute_choice')
    search_fields = (
        '=id',
        'source_value',
        'source_value_normalized',
        'key__name',
        'key__attribute__name',
        'attribute_choice__value',
    )
    readonly_fields = (*SYSTEM_FIELDS, 'source_value_normalized', 'catalog_attribute')
    fieldsets = (
        ('Значение Rossko', {'fields': ('key', ('source_value', 'source_value_normalized'))}),
        ('Значение каталога', {'fields': ('catalog_attribute', 'attribute_choice')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Атрибут каталога', ordering='key__attribute__name')
    def catalog_attribute(self, obj: RSCharacteristicValueMapping):
        return obj.key.attribute if obj and obj.key_id and obj.key.attribute_id else None


@admin.register(RSCharacteristic)
class RSCharacteristicAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'product', 'key', 'catalog_attribute', 'value', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('product', AutocompleteSelectMultipleFilter),
        ('product__brand', AutocompleteSelectMultipleFilter),
        ('key', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('product', 'product__brand', 'key', 'key__attribute')
    autocomplete_fields = ('product', 'key')
    date_hierarchy = 'created_at'
    search_fields = ('id', 'value', 'key__name', 'product__guid', 'product__article', 'product__name')
    readonly_fields = (*SYSTEM_FIELDS, 'catalog_attribute')
    fieldsets = (
        ('Характеристика товара', {'fields': ('product', ('key', 'catalog_attribute'), 'value')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Атрибут каталога', ordering='key__attribute__name')
    def catalog_attribute(self, obj: RSCharacteristic):
        return obj.key.attribute if obj.key_id and obj.key.attribute_id else None


@admin.register(RSMark)
class RSMarkAdmin(RosskoIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'model_count')
    list_display = ('id', 'name', 'vehicle_mark', 'model_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    list_filter = (('vehicle_mark', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('vehicle_mark',)
    autocomplete_fields = ('vehicle_mark',)
    list_editable = ('vehicle_mark',)
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'vehicle_mark__name')
    fieldsets = (
        ('Марка Rossko', {'fields': ('name',)}),
        ('Связь с каталогом', {'fields': ('vehicle_mark',)}),
        ('Сводка', {'fields': ('model_count',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(model_total=related_count(RSModel, 'mark_id'))
        )

    @admin.display(description='Моделей', ordering='model_total')
    def model_count(self, obj: RSMark):
        return getattr(obj, 'model_total', 0)


@admin.register(RSModel)
class RSModelAdmin(RosskoIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = SYSTEM_FIELDS
    list_display = ('id', 'mark', 'name', 'vehicle_model', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    list_filter = (
        ('mark', AutocompleteSelectMultipleFilter),
        ('vehicle_model', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('mark', 'vehicle_model')
    autocomplete_fields = ('mark', 'vehicle_model')
    list_editable = ('vehicle_model',)
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'mark__name', 'vehicle_model__name')
    fieldsets = (
        ('Модель Rossko', {'fields': (('mark', 'name'),)}),
        ('Связь с каталогом', {'fields': ('vehicle_model',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)


@admin.register(RSCarType)
class RSCarTypeAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'product', 'mark', 'model', 'begin_date', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('product', AutocompleteSelectMultipleFilter),
        ('model', AutocompleteSelectMultipleFilter),
        ('model__mark', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('product', 'product__brand', 'model', 'model__mark')
    autocomplete_fields = ('product', 'model')
    date_hierarchy = 'created_at'
    search_fields = ('id', 'product__guid', 'product__article', 'model__name', 'model__mark__name')
    readonly_fields = (*SYSTEM_FIELDS, 'engines')
    fieldsets = (
        ('Применимость', {'fields': ('product', 'model', 'begin_date', 'engines')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Марка', ordering='model__mark__name')
    def mark(self, obj: RSCarType):
        return obj.model.mark if obj.model_id else None
