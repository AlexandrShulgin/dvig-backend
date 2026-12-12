from django.contrib import admin, messages
from django.core.exceptions import ValidationError, PermissionDenied

from common.admin import (
    related_count,
    BaseModelAdmin,
    RelatedObjectNotEmptyFilter,
    EditableIntegrationFieldsMixin,
)

from .models import (
    SupplierOrder,
    SupplierOrderItem,
    SupplierOrderStatusChoices,
)
from .brand_matching import match_supplier_brands

from unfold.admin import TabularInline
from unfold.enums import ActionVariant
from unfold.decorators import action, display
from unfold.contrib.filters.admin import (
    RangeDateTimeFilter,
    ChoicesDropdownFilter,
    AutocompleteSelectMultipleFilter,
)


SUPPLIER_ORDER_STATUS_LABELS = {
    SupplierOrderStatusChoices.DRAFT: 'info',
    SupplierOrderStatusChoices.MANUAL_QUEUE: 'warning',
    SupplierOrderStatusChoices.SENT: 'primary',
    SupplierOrderStatusChoices.CONFIRMED: 'primary',
    SupplierOrderStatusChoices.SHIPPED: 'primary',
    SupplierOrderStatusChoices.RECEIVED: 'success',
    SupplierOrderStatusChoices.CANCELED: 'danger',
    SupplierOrderStatusChoices.ERROR: 'danger',
}


class SupplierOrderItemInline(TabularInline):
    model = SupplierOrderItem
    extra = 0
    fields = (
        'order_item',
        'article',
        'brand_name',
        'name',
        'quantity',
        'received_quantity',
        'purchase_price',
        'external_warehouse_id',
    )
    autocomplete_fields = ('order_item',)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('order_item', 'order_item__product', 'order_item__product__brand')
        )


@admin.register(SupplierOrder)
class SupplierOrderAdmin(BaseModelAdmin):
    actions_submit_line = ['place_order_action']

    def get_urls(self):
        from django.urls import path

        from .admin_statistics import SupplierStatisticsView

        return [
            path(
                'statistics/',
                self.admin_site.admin_view(SupplierStatisticsView.as_view(model_admin=self)),
                name='suppliers_statistics',
            ),
            *super().get_urls(),
        ]

    list_display = (
        'id',
        'supplier_code',
        'status_badge',
        'order',
        'external_id',
        'item_count',
        'sent_at',
        'created_by',
        'created_at',
    )
    list_display_links = ('id', 'supplier_code')
    list_filter = (
        ('supplier_code', ChoicesDropdownFilter),
        ('status', ChoicesDropdownFilter),
        ('order', AutocompleteSelectMultipleFilter),
        ('created_at', RangeDateTimeFilter),
        'is_active',
    )
    list_select_related = ('order', 'order__city', 'order__customer', 'created_by')
    autocomplete_fields = ('order', 'created_by')
    search_fields = ('id', 'external_id', 'order__number', 'comment', 'items__article')
    readonly_fields = ('id', 'created_at', 'updated_at', 'response_data', 'sent_at', 'confirmed_at', 'received_at')
    inlines = (SupplierOrderItemInline,)
    date_hierarchy = 'created_at'
    list_fullwidth = True
    list_horizontal_scrollbar_top = True

    fieldsets = (
        (
            'Заказ поставщику',
            {
                'fields': (
                    ('supplier_code', 'status'),
                    'order',
                    ('external_id', 'contract_id'),
                    'comment',
                    'error_message',
                    'is_active',
                )
            },
        ),
        (
            'Хронология',
            {'fields': (('sent_at', 'confirmed_at', 'received_at'),)},
        ),
        (
            'Служебное',
            {'fields': (('id', 'created_at', 'updated_at'), 'response_data')},
        ),
    )

    def get_queryset(self, request):
        from django.db.models import Count

        return super().get_queryset(request).annotate(item_total=Count('items', distinct=True))

    @display(description='Статус', ordering='status', label=SUPPLIER_ORDER_STATUS_LABELS)
    def status_badge(self, obj):
        return obj.status, obj.get_status_display()

    @display(description='Позиций', ordering='item_total')
    def item_count(self, obj):
        return obj.item_total

    def save_model(self, request, obj, form, change):
        """Смена статуса в админке проходит через статус-машину (suppliers.services)"""

        if not (change and 'status' in form.changed_data):
            super().save_model(request, obj, form, change)
            return

        from suppliers.services import can_transition, change_supplier_order_status

        old_status = SupplierOrder.objects.only('status').get(pk=obj.pk).status
        new_status = obj.status

        if old_status == new_status:
            super().save_model(request, obj, form, change)
            return

        if not can_transition(old_status, new_status):
            labels = dict(SupplierOrderStatusChoices.choices)
            obj.status = old_status
            super().save_model(request, obj, form, change)
            self.message_user(
                request,
                f'Переход «{labels.get(old_status, old_status)}» → «{labels.get(new_status, new_status)}» '
                f'недопустим. Статус не изменён.',
                level=messages.ERROR,
            )
            return

        obj.status = old_status
        super().save_model(request, obj, form, change)
        change_supplier_order_status(obj, new_status, user=request.user)

    @action(description='Оформить у поставщика', icon='shopping_cart_checkout', variant=ActionVariant.SUCCESS)
    def place_order_action(self, request, obj: SupplierOrder):
        from suppliers.base import SupplierProviderError
        from suppliers.services import place_supplier_order

        try:
            result = place_supplier_order(obj, user=request.user)
        except ValidationError as error:
            self.message_user(request, '; '.join(error.messages), level=messages.ERROR)
            return
        except SupplierProviderError as error:
            self.message_user(request, str(error), level=messages.ERROR)
            return

        if result.status == SupplierOrderStatusChoices.SENT:
            self.message_user(request, f'Заказ оформлен у поставщика: {result.external_id}', level=messages.SUCCESS)
        elif result.status == SupplierOrderStatusChoices.MANUAL_QUEUE:
            self.message_user(
                request,
                'У поставщика нет API-оформления: заказ поставлен в очередь ручного оформления',
                level=messages.WARNING,
            )
        elif result.status == SupplierOrderStatusChoices.ERROR:
            self.message_user(request, f'Ошибка оформления: {result.error_message}', level=messages.ERROR)

    def has_place_order_action_permission(self, request, obj=None):
        if obj is None:
            return True
        instance = obj if isinstance(obj, SupplierOrder) else self.get_object(request, obj)
        return instance is not None and instance.status in {
            SupplierOrderStatusChoices.DRAFT,
            SupplierOrderStatusChoices.MANUAL_QUEUE,
            SupplierOrderStatusChoices.ERROR,
        }


@admin.register(SupplierOrderItem)
class SupplierOrderItemAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'supplier_order',
        'order_item',
        'article',
        'brand_name',
        'quantity',
        'received_quantity',
        'purchase_price',
        'created_at',
    )
    list_display_links = ('id', 'article')
    list_filter = (
        ('supplier_order', AutocompleteSelectMultipleFilter),
        ('created_at', RangeDateTimeFilter),
    )
    list_select_related = ('supplier_order', 'order_item', 'order_item__product', 'order_item__product__brand')
    autocomplete_fields = ('supplier_order', 'order_item')
    search_fields = ('id', 'article', 'brand_name', 'name', 'supplier_order__external_id')
    readonly_fields = ('id', 'created_at', 'updated_at')
    list_fullwidth = True


class CatalogBrandNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть бренд каталога'
    parameter_name = 'catalog_brand_not_empty'
    field_name = 'brand'


class WarehouseNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть склад каталога'
    parameter_name = 'warehouse_not_empty'
    field_name = 'warehouse'


class SupplierBrandAdmin(EditableIntegrationFieldsMixin, BaseModelAdmin):
    """Общие связи, фильтры и счётчик товаров бренда поставщика"""

    product_model = None
    actions = ('match_catalog_brands',)
    list_filter = (CatalogBrandNotEmptyFilter, ('brand', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('brand',)
    autocomplete_fields = ('brand',)
    list_editable = ('brand',)

    def get_readonly_fields(self, request, obj=None):
        return (*super().get_readonly_fields(request, obj), 'id', 'created_at', 'updated_at', 'product_count')

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(product_total=related_count(self.product_model, 'brand_id'))
        )

    @admin.display(description='Товаров', ordering='product_total')
    def product_count(self, obj):
        return getattr(obj, 'product_total', 0)

    @admin.action(description='Сопоставить с брендами каталога по точному имени', permissions=['change'])
    def match_catalog_brands(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        result = match_supplier_brands(queryset)
        self.message_user(
            request,
            f'Сопоставлено: {result.matched}; без совпадения: {result.unmatched}; '
            f'неоднозначных: {result.ambiguous}; сохранено связей: {result.preserved}',
            messages.SUCCESS,
        )

    def has_delete_permission(self, request, obj=...):
        return False


class SupplierWarehouseAdmin(EditableIntegrationFieldsMixin, BaseModelAdmin):
    """Общие связи, фильтры и счётчик предложений склада поставщика"""

    stock_model = None
    list_filter = (WarehouseNotEmptyFilter, ('warehouse', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('warehouse', 'warehouse__seller_branch', 'warehouse__seller_branch__seller')
    autocomplete_fields = ('warehouse',)
    list_editable = ('warehouse',)

    def get_readonly_fields(self, request, obj=None):
        return (*super().get_readonly_fields(request, obj), 'id', 'created_at', 'updated_at', 'stock_count')

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(stock_total=related_count(self.stock_model, 'warehouse_id'))
        )

    @admin.display(description='Предложений', ordering='stock_total')
    def stock_count(self, obj):
        return getattr(obj, 'stock_total', 0)
