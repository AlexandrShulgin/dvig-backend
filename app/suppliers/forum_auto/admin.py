from django import forms
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.widgets import AutocompleteSelect

from common.admin import (
    related_count,
    BaseModelAdmin,
    ReadOnlyModelAdmin,
    RelatedObjectNotEmptyFilter,
    EditableIntegrationFieldsMixin,
    ReadOnlyTabularInlineModelAdmin,
)
from catalog.models import PartType
from suppliers.common.admin import (
    SupplierBrandAdmin,
    SupplierWarehouseAdmin,
    WarehouseNotEmptyFilter,
    CatalogBrandNotEmptyFilter,
)

from .models import FABrand, FAStock, FAPicture, FAProduct, FAWarehouse

from unfold.decorators import display
from unfold.contrib.filters.admin import DropdownFilter, AutocompleteSelectMultipleFilter


class CatalogPartTypeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    parameter_name = 'catalog_part_type_not_empty'
    field_name = 'part_type'


class CatalogWarehouseNotEmptyFilter(RelatedObjectNotEmptyFilter):
    parameter_name = 'catalog_warehouse_not_empty'
    field_name = 'warehouse'


class ProductPhotosFilter(DropdownFilter):
    title = 'Наличие фото'
    parameter_name = 'has_photos'

    def lookups(self, request, model_admin):
        return ('yes', 'Есть'), ('no', 'Нет')

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(photo_total__gt=0)
        if self.value() == 'no':
            return queryset.filter(photo_total=0)
        return queryset


class ForumAutoPartTypeForm(forms.Form):
    part_type = forms.ModelChoiceField(
        label='Тип запчасти',
        queryset=PartType.objects.order_by('name'),
    )

    def __init__(self, *args, admin_site, **kwargs):
        super().__init__(*args, **kwargs)
        widget = AutocompleteSelect(FAProduct._meta.get_field('part_type'), admin_site)
        widget.choices = self.fields['part_type'].choices
        self.fields['part_type'].widget = widget


class ForumAutoStockInline(ReadOnlyTabularInlineModelAdmin):
    model = FAStock
    fields = ('warehouse', 'wholesale_price', 'quantity', 'updated_at')
    readonly_fields = fields
    show_change_link = True


class ForumAutoPictureInline(ReadOnlyTabularInlineModelAdmin):
    model = FAPicture
    fields = ('image',)
    readonly_fields = fields


@admin.register(FAWarehouse)
class ForumAutoWarehouseAdmin(SupplierWarehouseAdmin):
    stock_model = FAStock
    get_readonly_fields = BaseModelAdmin.get_readonly_fields
    list_display = ('id', 'name', 'warehouse', 'stock_count', 'is_active', 'updated_at')
    list_display_links = ('name',)
    search_fields = ('name', 'warehouse__name')


@admin.register(FABrand)
class ForumAutoBrandAdmin(SupplierBrandAdmin, ReadOnlyModelAdmin):
    product_model = FAProduct
    list_display = ('id', 'name', 'brand', 'product_count', 'is_active', 'updated_at')
    list_display_links = ('name',)
    search_fields = ('name', 'brand__name')


@admin.register(FAProduct)
class ForumAutoProductAdmin(EditableIntegrationFieldsMixin, ReadOnlyModelAdmin):
    actions = ('assign_part_type', 'publish_selected_to_catalog', 'download_selected_images')
    list_display = (
        'id',
        'external_id',
        'brand',
        'article',
        'name',
        'part_type',
        'minimum_order_quantity',
        'is_returnable',
        'photo_count',
        'images_checked_at',
        'is_active',
        'updated_at',
    )
    list_display_links = ('external_id', 'name')
    list_filter = (
        CatalogPartTypeNotEmptyFilter,
        ('brand', AutocompleteSelectMultipleFilter),
        ('part_type', AutocompleteSelectMultipleFilter),
        ProductPhotosFilter,
        'is_returnable',
        'is_active',
    )
    list_editable = ('part_type',)
    list_select_related = ('brand', 'part_type')
    autocomplete_fields = ('brand', 'part_type')
    search_fields = ('=external_id', '=article', 'brand__name', 'name')
    inlines = (ForumAutoStockInline, ForumAutoPictureInline)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(photo_total=related_count(FAPicture, 'product_id'))

    @display(description='Фото', ordering='photo_total')
    def photo_count(self, obj: FAProduct):
        return obj.photo_total

    @admin.action(description='Назначить выбранным тип запчасти', permissions=['change'])
    def assign_part_type(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        form = ForumAutoPartTypeForm(
            request.POST if 'apply' in request.POST else None,
            admin_site=self.admin_site,
        )
        if 'apply' in request.POST:
            if form.is_valid():
                updated = queryset.update(part_type=form.cleaned_data['part_type'])
                self.message_user(request, f'Тип запчасти назначен товарам: {updated}.', level=messages.SUCCESS)
                return HttpResponseRedirect(request.get_full_path())
            form.data = form.data.copy()
            form.data['part_type'] = ''

        context = {
            **self.admin_site.each_context(request),
            'title': 'Назначение типа запчасти',
            'form': form,
            'opts': self.model._meta,
            'products_count': queryset.count(),
            'selected': request.POST.getlist(ACTION_CHECKBOX_NAME),
            'action_checkbox_name': ACTION_CHECKBOX_NAME,
            'select_across': request.POST.get('select_across', '0'),
            'changelist_url': reverse('admin:forum_auto_faproduct_changelist'),
        }
        return TemplateResponse(request, 'admin/forum_auto/faproduct/assign_part_type.html', context)

    @admin.action(description='Опубликовать выбранные в каталог', permissions=['change'])
    def publish_selected_to_catalog(self, request, queryset):
        from .etl import ForumAutoCatalogPublishETL

        return self.queue_etl(request, queryset, ForumAutoCatalogPublishETL)

    @admin.action(description='Загрузить / обновить фотографии', permissions=['change'])
    def download_selected_images(self, request, queryset):
        from .etl import ForumAutoImagesETL

        return self.queue_etl(request, queryset, ForumAutoImagesETL, refresh=True)

    def queue_etl(self, request, queryset, etl_class, **parameters):
        from etl.services import enqueue_registered_etl

        if not etl_class.has_run_permission(request.user):
            raise PermissionDenied
        parameters['product_ids'] = list(queryset.values_list('pk', flat=True))
        if not parameters['product_ids']:
            return None
        etl_run = enqueue_registered_etl(
            slug=etl_class.__name__,
            parameters=parameters,
            queued_by=request.user,
        )
        return HttpResponseRedirect(reverse('admin:etl_etl_change', args=(etl_run.pk,)))


@admin.register(FAStock)
class ForumAutoStockAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'product', 'warehouse', 'wholesale_price', 'quantity', 'updated_at')
    list_filter = (('warehouse', AutocompleteSelectMultipleFilter),)
    list_select_related = ('product', 'product__brand', 'warehouse')
    search_fields = ('product__external_id', 'product__article', 'product__name', 'product__brand__name')
