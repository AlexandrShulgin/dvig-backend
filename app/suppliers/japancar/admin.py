from io import BytesIO

from django.http import Http404, FileResponse, HttpResponse
from django.urls import reverse
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.contrib.admin.utils import unquote

from common.admin import (
    related_count,
    BaseModelAdmin,
    ImportExportMixin,
    ReadOnlyModelAdmin,
    RelatedObjectNotEmptyFilter,
    EditableIntegrationFieldsMixin,
)
from etl.services import enqueue_registered_etl

from .export import write_drom_workbook
from .models import JCBody, JCMark, JCTown, JCModel, JCEngine, JCRegion, JCSeller, JCCountry, JCProduct, JCPartType

from unfold.decorators import action
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


@admin.register(JCCountry)
class JCCountryAdmin(ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'name', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = ('is_active',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name')


@admin.register(JCRegion)
class JCRegionAdmin(ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'name', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = ('is_active',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name')


@admin.register(JCTown)
class JCTownAdmin(ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'region', 'name', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (('region', AutocompleteSelectMultipleFilter), 'is_active')

    list_select_related = ('region',)
    autocomplete_fields = ('region',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'region__name')


@admin.register(JCSeller)
class JCSellerAdmin(BaseModelAdmin, ImportExportMixin):
    actions_detail = ['refresh_drom_products', 'download_drom_workbook']
    list_display = ('id', 'region', 'town', 'warehouse', 'name', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (
        ('region', AutocompleteSelectMultipleFilter),
        ('town', AutocompleteSelectMultipleFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = (
        'region',
        'town',
        'warehouse',
        'warehouse__seller_branch',
        'warehouse__seller_branch__seller',
    )
    autocomplete_fields = ('region', 'town', 'warehouse')
    autocomplete_depends_on = {
        'town': 'region',
    }

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'region__name', 'town__name')

    def has_refresh_drom_permission(self, request, object_id: str) -> bool:
        return request.user.is_superuser

    def has_download_drom_permission(self, request, object_id: str) -> bool:
        seller = self.get_object(request, unquote(object_id))
        return bool(
            seller and self.has_view_permission(request, seller) and request.user.has_perm('japancar.view_jcproduct')
        )

    @action(
        description='Обновить товары для Дрома',
        icon='refresh',
        url_path='refresh-drom-products',
        permissions=['refresh_drom'],
        dialog={
            'title': 'Обновить товары продавца для Дрома?',
            'description': 'JapanCar будет опрошен в фоне. Карточки и фото сохранятся для выгрузки в Excel.',
            'form_submit_text': 'Обновить',
        },
    )
    def refresh_drom_products(self, request, form, object_id: str):
        seller = self.get_object(request, unquote(object_id))
        if seller is None:
            raise Http404
        run = enqueue_registered_etl(
            slug='JapanCarProductsETL',
            parameters={'jc_seller_id': seller.pk, 'export_only': True},
            queued_by=request.user,
        )
        return HttpResponse(headers={'HX-Redirect': reverse('admin:etl_etl_change', args=(run.pk,))})

    @action(
        description='Скачать Excel для Дрома',
        icon='download',
        url_path='download-drom-workbook',
        permissions=['download_drom'],
    )
    def download_drom_workbook(self, request, object_id: str):
        seller_id = int(unquote(object_id))
        file = BytesIO()
        if not write_drom_workbook(seller_id=seller_id, file=file):
            messages.warning(request, 'У продавца нет активных товаров для выгрузки.')
            return redirect('admin:japancar_jcseller_change', object_id)
        file.seek(0)
        return FileResponse(file, as_attachment=True, filename=f'japancar-{seller_id}-drom.xlsx')


class PartTypeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть тип запчасти'
    parameter_name = 'part_type_not_empty'
    field_name = 'part_type'


class CatalogProductNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Загружен в каталог'
    parameter_name = 'catalog_product_not_empty'
    field_name = 'product'


class VehicleMarkNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть марка авто'
    parameter_name = 'vehicle_mark_not_empty'
    field_name = 'vehicle_mark'


class JCModelMarkVehicleMarkNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'У марки есть связь с авто'
    parameter_name = 'mark_vehicle_mark_not_empty'
    field_name = 'mark__vehicle_mark'


class VehicleModelNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть модель авто'
    parameter_name = 'vehicle_model_not_empty'
    field_name = 'vehicle_model'


class VehicleBodyNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть кузов авто'
    parameter_name = 'vehicle_body_not_empty'
    field_name = 'vehicle_body'


class VehicleEngineNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть двигатель авто'
    parameter_name = 'vehicle_engine_not_empty'
    field_name = 'vehicle_engine'


@admin.register(JCPartType)
class JCPartTypeAdmin(ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'name', 'part_type', 'supplier_product_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (PartTypeNotEmptyFilter, 'is_active')

    list_select_related = ('part_type',)
    autocomplete_fields = list_select_related

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name')

    list_editable = ('part_type',)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                supplier_product_total=related_count(JCProduct, 'part_type_id', is_active=True),
            )
        )

    @admin.display(description='Товаров JapanCar', ordering='supplier_product_total')
    def supplier_product_count(self, obj: JCPartType) -> int:
        return obj.supplier_product_total

    def has_change_permission(self, *args, **kwargs):
        return True

    def get_readonly_fields(self, request, obj=None):
        """Разрешаем редактировать только поля из list_editable"""

        all_editable_fields: list[str] = [
            f.name for f in self.model._meta.get_fields() if f.editable and not f.auto_created
        ]
        editable_fields: tuple[str] = getattr(self, 'list_editable', ())

        return [field for field in all_editable_fields if field not in editable_fields]


@admin.register(JCMark)
class JCMarkAdmin(EditableIntegrationFieldsMixin, ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'name', 'name_format', 'vehicle_mark', 'brand', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (
        VehicleMarkNotEmptyFilter,
        ('vehicle_mark', AutocompleteSelectMultipleFilter),
        ('brand', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('vehicle_mark', 'brand')
    autocomplete_fields = list_select_related

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'name_format')

    list_editable = ('vehicle_mark', 'brand')

    list_per_page = 25


@admin.register(JCModel)
class JCModelAdmin(EditableIntegrationFieldsMixin, ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'mark', 'name', 'vehicle_model', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (
        VehicleModelNotEmptyFilter,
        JCModelMarkVehicleMarkNotEmptyFilter,
        ('mark', AutocompleteSelectMultipleFilter),
        ('vehicle_model', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = ('mark', 'mark__vehicle_mark', 'vehicle_model')
    autocomplete_fields = ('mark', 'vehicle_model')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'mark__name')

    list_editable = ('vehicle_model',)  # TODO: Отключить когда проставим большинство


class BaseBodyOrEngineModelAdmin(ReadOnlyModelAdmin, ImportExportMixin):
    list_display_links = ('code',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'code')


@admin.register(JCBody)
class JCBodyAdmin(EditableIntegrationFieldsMixin, BaseBodyOrEngineModelAdmin):
    list_display = ('id', 'code', 'mark', 'model', 'vehicle_body', 'is_active', 'created_at', 'updated_at')
    list_editable = ('vehicle_body',)
    list_filter = (
        VehicleBodyNotEmptyFilter,
        ('mark', AutocompleteSelectMultipleFilter),
        ('model', AutocompleteSelectMultipleFilter),
        ('vehicle_body', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('mark', 'model', 'vehicle_body')
    autocomplete_fields = list_select_related
    autocomplete_depends_on = {
        'model': 'mark',
    }


@admin.register(JCEngine)
class JCEngineAdmin(EditableIntegrationFieldsMixin, BaseBodyOrEngineModelAdmin):
    list_display = ('id', 'code', 'mark', 'model', 'vehicle_engine', 'is_active', 'created_at', 'updated_at')
    list_editable = ('vehicle_engine',)
    list_filter = (
        VehicleEngineNotEmptyFilter,
        ('mark', AutocompleteSelectMultipleFilter),
        ('model', AutocompleteSelectMultipleFilter),
        ('vehicle_engine', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('mark', 'model', 'vehicle_engine')
    autocomplete_fields = list_select_related
    autocomplete_depends_on = {
        'model': 'mark',
    }


@admin.register(JCProduct)
class JCProductAdmin(ReadOnlyModelAdmin):
    list_display = (
        'id',
        'seller',
        'part_type',
        'mark',
        'model',
        'name',
        'price',
        'has_catalog_product',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id', 'name')
    list_filter = (
        ('seller', AutocompleteSelectMultipleFilter),
        ('part_type', AutocompleteSelectMultipleFilter),
        ('mark', AutocompleteSelectMultipleFilter),
        ('model', AutocompleteSelectMultipleFilter),
        CatalogProductNotEmptyFilter,
        'is_active',
    )
    list_select_related = ('seller', 'part_type', 'mark', 'model', 'product')
    search_fields = ('=marking', 'mark__name', 'name')

    @admin.display(description='В каталоге', boolean=True, ordering='product_id')
    def has_catalog_product(self, obj: JCProduct) -> bool:
        return obj.product_id is not None
