from django.http import HttpResponseRedirect
from django.urls import reverse
from django.contrib import admin
from django.core.exceptions import PermissionDenied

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
from suppliers.common.admin import (
    SupplierBrandAdmin,
    SupplierWarehouseAdmin,
    WarehouseNotEmptyFilter,
    CatalogBrandNotEmptyFilter,
)

from .models import SMBrand, SMPrice, SMProduct, SMWarehouse

from unfold.contrib.filters.admin import FieldTextFilter, AutocompleteSelectMultipleFilter


class ShateMIntegrationFieldsAdminMixin(EditableIntegrationFieldsMixin):
    extra_readonly_fields = SYSTEM_FIELDS

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        readonly_fields.extend(getattr(self, 'extra_readonly_fields', ()))
        return list(dict.fromkeys(readonly_fields))


class CatalogProductNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Загружен в каталог'
    parameter_name = 'catalog_product_not_empty'
    field_name = 'product'


class SMPriceByProductInline(ReadOnlyTabularInlineModelAdmin):
    model = SMPrice
    fields = (
        'warehouse',
        'catalog_warehouse',
        'price_value',
        'price_with_margin',
        'currency_code',
        'quantity_available',
        'quantity_type',
        'priority',
        'is_active',
        'updated_at',
    )
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('warehouse', 'warehouse__warehouse')

    @admin.display(description='Склад каталога', ordering='warehouse__warehouse__name')
    def catalog_warehouse(self, obj: SMPrice):
        return obj.warehouse.warehouse if obj.warehouse_id and obj.warehouse.warehouse_id else None


@admin.register(SMWarehouse)
class SMWarehouseAdmin(SupplierWarehouseAdmin, ImportExportMixin):
    stock_model = SMPrice
    get_readonly_fields = BaseModelAdmin.get_readonly_fields
    list_display = ('id', 'name', 'code', 'city', 'warehouse', 'stock_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'code', 'city', 'warehouse__name', 'warehouse__seller_branch__seller__name')
    fieldsets = (
        ('Склад Шате-М', {'fields': (('name', 'code'), 'city', 'warehouse')}),
        ('Сводка', {'fields': ('stock_count',)}),
        SYSTEM_FIELDSET,
    )
    readonly_fields = (*SYSTEM_FIELDS, 'stock_count')


@admin.register(SMBrand)
class SMBrandAdmin(SupplierBrandAdmin, ReadOnlyModelAdmin, ImportExportMixin):
    product_model = SMProduct
    list_display = (
        'id',
        'name',
        'brand',
        'country',
        'product_count',
        'extended_warranty',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        CatalogBrandNotEmptyFilter,
        ('brand', AutocompleteSelectMultipleFilter),
        'extended_warranty',
        'is_active',
    )
    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'description', 'country', 'brand__name')
    fieldsets = (
        ('Бренд Шате-М', {'fields': ('name', 'description', 'country')}),
        ('Ссылки', {'fields': (('url', 'catalog_url'),)}),
        ('Флаги', {'fields': ('extended_warranty',)}),
        ('Связь с каталогом', {'fields': ('brand',)}),
        ('Сводка', {'fields': ('product_count',)}),
        SYSTEM_FIELDSET,
    )


@admin.register(SMProduct)
class SMProductAdmin(ShateMIntegrationFieldsAdminMixin, ReadOnlyModelAdmin):
    actions = ('publish_selected_to_catalog',)

    @admin.action(description='Опубликовать выбранные в каталог', permissions=['publish'])
    def publish_selected_to_catalog(self, request, queryset):
        from etl.services import enqueue_registered_etl

        from .etl import ShateMCatalogPublishETL

        if not ShateMCatalogPublishETL.has_run_permission(request.user):
            raise PermissionDenied
        ids = list(queryset.values_list('pk', flat=True))
        if not ids:
            return None
        run = enqueue_registered_etl(
            slug=ShateMCatalogPublishETL.__name__, parameters={'product_ids': ids}, queued_by=request.user
        )
        return HttpResponseRedirect(reverse('admin:etl_etl_change', args=(run.pk,)))

    def has_publish_permission(self, request):
        return request.user.is_superuser

    extra_readonly_fields = (*SYSTEM_FIELDS, 'price_count', 'image_count')
    list_display = (
        'id',
        'brand',
        'article',
        'shatem_id',
        'code',
        'name',
        'unit_of_measure',
        'price_count',
        'image_count',
        'has_catalog_product',
        'product',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id', 'name')
    list_filter = (
        ('brand', AutocompleteSelectMultipleFilter),
        CatalogProductNotEmptyFilter,
        'has_applicability',
        'is_active',
    )
    list_select_related = ('brand', 'brand__brand', 'product', 'product__brand', 'product__seller')
    autocomplete_fields = ('brand', 'product')
    list_editable = ('product',)
    date_hierarchy = 'created_at'
    search_fields = ('=article', '=code', 'brand__name', 'name')
    fieldsets = (
        ('Товар Шате-М', {'fields': (('brand', 'article'), ('shatem_id', 'code'), 'name', 'description')}),
        ('Ед. измерения', {'fields': ('unit_of_measure',)}),
        ('Прайс', {'fields': ('barcode', 'customs_code', 'minimum_order_quantity')}),
        ('Сертификация', {'fields': ('certificate_required', 'certificate_url')}),
        ('Расширенная информация', {'classes': ('collapse',), 'fields': ('extended_description',)}),
        ('Характеристики', {'classes': ('collapse',), 'fields': ('characteristics',)}),
        ('Оригинальные номера', {'classes': ('collapse',), 'fields': ('originals',)}),
        ('Применимость', {'classes': ('collapse',), 'fields': ('has_applicability', 'applicability')}),
        ('Связь с каталогом', {'fields': ('product',)}),
        ('Фото', {'classes': ('collapse',), 'fields': ('image_count', 'image_urls', 'content_ids')}),
        ('Сырые данные', {'classes': ('collapse',), 'fields': ('raw_article',)}),
        ('Сводка', {'fields': ('price_count',)}),
        SYSTEM_FIELDSET,
    )
    inlines = (SMPriceByProductInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(price_total=related_count(SMPrice, 'product_id'))
        )

    @admin.display(description='В каталоге', boolean=True, ordering='product_id')
    def has_catalog_product(self, obj: SMProduct) -> bool:
        return obj.product_id is not None

    @admin.display(description='Предложений', ordering='price_total')
    def price_count(self, obj: SMProduct):
        return getattr(obj, 'price_total', 0)

    @admin.display(description='Фото')
    def image_count(self, obj: SMProduct):
        return len(obj.image_urls or [])


@admin.register(SMPrice)
class SMPriceAdmin(ReadOnlyModelAdmin):
    list_display = (
        'id',
        'product',
        'warehouse',
        'price_id',
        'agreement_code',
        'price_value',
        'price_with_margin',
        'currency_code',
        'quantity_available',
        'quantity_type',
        'priority',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('price_id', FieldTextFilter),
        ('agreement_code', FieldTextFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        ('product__brand', AutocompleteSelectMultipleFilter),
        'currency_code',
        'quantity_type',
        'is_sale',
        'is_import',
        'is_free',
        'is_active',
    )
    list_select_related = ('product', 'product__brand', 'warehouse', 'warehouse__warehouse')
    autocomplete_fields = ('product', 'warehouse')
    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'price_id',
        'agreement_code',
        'product__shatem_id',
        'product__article',
        'product__name',
        'product__brand__name',
        'warehouse__name',
        'warehouse__code',
    )
    readonly_fields = (*SYSTEM_FIELDS, 'catalog_warehouse')
    fieldsets = (
        ('Ценовое предложение Шате-М', {'fields': ('product', ('warehouse', 'catalog_warehouse'))}),
        (
            'Идентификация',
            {'fields': ('price_id', 'agreement_code', 'price_type')},
        ),
        (
            'Цена',
            {
                'fields': (
                    ('price_value', 'price_with_margin', 'price_recommended'),
                    'currency_code',
                )
            },
        ),
        (
            'Количество',
            {
                'fields': (
                    'quantity_available',
                    'quantity_type',
                    ('multiplicity', 'minimum', 'maximum'),
                )
            },
        ),
        (
            'Доп. информация',
            {
                'classes': ('collapse',),
                'fields': (
                    'city',
                    ('is_sale', 'is_return_allowed', 'is_import', 'is_free'),
                    'warning_text',
                    'comment',
                ),
            },
        ),
        (
            'Логистика',
            {
                'classes': ('collapse',),
                'fields': ('priority', 'hash_id', 'shipping_date_time', 'delivery_date_times'),
            },
        ),
        ('Сырые данные', {'classes': ('collapse',), 'fields': ('raw_price',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Склад каталога', ordering='warehouse__warehouse__name')
    def catalog_warehouse(self, obj: SMPrice):
        return obj.warehouse.warehouse if obj.warehouse_id and obj.warehouse.warehouse_id else None
