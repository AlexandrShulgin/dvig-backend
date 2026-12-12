from django.contrib import admin
from django.db.models import F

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
from catalog.models import AttributeChoice, DataTypeChoices
from suppliers.common.admin import (
    SupplierBrandAdmin,
    SupplierWarehouseAdmin,
    WarehouseNotEmptyFilter,
    CatalogBrandNotEmptyFilter,
)

from .models import (
    ATCar,
    ATMark,
    ATPart,
    ATUnit,
    ATBrand,
    ATModel,
    ATStock,
    ATCountry,
    ATBodyType,
    ATPartType,
    ATProperty,
    ATWarehouse,
    ATPropertyKey,
    ATPartRelation,
    ATPropertyValueMapping,
    ATPartRelationTypeChoices,
)

from unfold.admin import TabularInline
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


class AutoTradeIntegrationFieldsAdminMixin(EditableIntegrationFieldsMixin):
    extra_readonly_fields = SYSTEM_FIELDS

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        readonly_fields.extend(getattr(self, 'extra_readonly_fields', ()))
        return list(dict.fromkeys(readonly_fields))


class PartTypeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть тип запчасти'
    parameter_name = 'part_type_not_empty'
    field_name = 'part_type'


class UnitNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть единица измерения'
    parameter_name = 'unit_not_empty'
    field_name = 'unit'


class CatalogProductNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Загружен в каталог'
    parameter_name = 'catalog_product_not_empty'
    field_name = 'product'


class AttributeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть атрибут каталога'
    parameter_name = 'attribute_not_empty'
    field_name = 'attribute'


class AttributeChoiceNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть вариант каталога'
    parameter_name = 'attribute_choice_not_empty'
    field_name = 'attribute_choice'


class VehicleMarkNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть марка авто'
    parameter_name = 'vehicle_mark_not_empty'
    field_name = 'vehicle_mark'


class ATModelMarkVehicleMarkNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'У марки есть связь с авто'
    parameter_name = 'mark_vehicle_mark_not_empty'
    field_name = 'mark__vehicle_mark'


class VehicleModelNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть модель авто'
    parameter_name = 'vehicle_model_not_empty'
    field_name = 'vehicle_model'


class BodyTypeNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть тип кузова'
    parameter_name = 'body_type_not_empty'
    field_name = 'body_type'


class VehicleGenerationNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть поколение авто'
    parameter_name = 'vehicle_generation_not_empty'
    field_name = 'vehicle_generation'


class VehicleBodyNotEmptyFilter(RelatedObjectNotEmptyFilter):
    title = 'Есть кузов авто'
    parameter_name = 'vehicle_body_not_empty'
    field_name = 'vehicle_body'


class ATStockByPartInline(ReadOnlyTabularInlineModelAdmin):
    model = ATStock
    fields = (
        'warehouse',
        'catalog_warehouse',
        'whole_price',
        'quantity_total',
        'quantity_packed',
        'quantity_unpacked',
        'delivery_period',
        'in_way',
        'is_active',
        'updated_at',
    )
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                'warehouse',
                'warehouse__warehouse',
                'warehouse__warehouse__seller_branch',
                'warehouse__warehouse__seller_branch__seller',
            )
        )

    @admin.display(description='Склад каталога', ordering='warehouse__warehouse__name')
    def catalog_warehouse(self, obj: ATStock):
        return obj.warehouse.warehouse if obj.warehouse_id and obj.warehouse.warehouse_id else None

    @admin.display(description='Всего')
    def quantity_total(self, obj: ATStock) -> int:
        return obj.quantity


class ATPropertyByPartInline(ReadOnlyTabularInlineModelAdmin):
    model = ATProperty
    fields = ('key', 'catalog_attribute', 'value', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('key', 'key__attribute')

    @admin.display(description='Атрибут каталога', ordering='key__attribute__name')
    def catalog_attribute(self, obj: ATProperty):
        return obj.key.attribute if obj.key_id and obj.key.attribute_id else None


class ATApplicabilityByPartInline(ReadOnlyTabularInlineModelAdmin):
    model = ATPart.applicability.through
    verbose_name = 'Применимость'
    verbose_name_plural = 'Применимость'
    fields = ('atcar', 'vehicle_generation', 'vehicle_body', 'years_display')
    readonly_fields = fields

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                'atcar',
                'atcar__mark',
                'atcar__model',
                'atcar__body_type',
                'atcar__vehicle_generation',
                'atcar__vehicle_body',
            )
        )

    @admin.display(description='Поколение каталога', ordering='atcar__vehicle_generation__name')
    def vehicle_generation(self, obj):
        return obj.atcar.vehicle_generation

    @admin.display(description='Кузов каталога', ordering='atcar__vehicle_body__code')
    def vehicle_body(self, obj):
        return obj.atcar.vehicle_body

    @admin.display(description='Годы')
    def years_display(self, obj):
        year_to = obj.atcar.year_to or 'н.в.'
        return f'{obj.atcar.year_from} - {year_to}'


class ATPartByApplicabilityInline(ReadOnlyTabularInlineModelAdmin):
    model = ATPart.applicability.through
    verbose_name = 'Товар'
    verbose_name_plural = 'Товары с этой применимостью'
    fields = ('atpart', 'brand', 'part_type', 'vendor_code', 'catalog_product')
    readonly_fields = fields

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                'atpart',
                'atpart__brand',
                'atpart__part_type',
                'atpart__product',
            )
        )

    @admin.display(description='Бренд', ordering='atpart__brand__name')
    def brand(self, obj):
        return obj.atpart.brand

    @admin.display(description='Тип', ordering='atpart__part_type__name')
    def part_type(self, obj):
        return obj.atpart.part_type

    @admin.display(description='Артикул', ordering='atpart__vendor_code')
    def vendor_code(self, obj):
        return obj.atpart.vendor_code

    @admin.display(description='Товар каталога', ordering='atpart__product__name')
    def catalog_product(self, obj):
        return obj.atpart.product


class ATPartRelationInline(ReadOnlyTabularInlineModelAdmin):
    model = ATPartRelation
    fk_name = 'from_part'
    relation_type: str
    fields = ('to_part', 'relation_brand', 'relation_vendor_code', 'relation_name')
    readonly_fields = fields
    show_change_link = True
    per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).filter(relation_type=self.relation_type).select_related('to_part__brand')

    @admin.display(description='Бренд')
    def relation_brand(self, obj):
        return obj.to_part.brand

    @admin.display(description='Артикул')
    def relation_vendor_code(self, obj):
        return obj.to_part.vendor_code

    @admin.display(description='Название')
    def relation_name(self, obj):
        return obj.to_part.name


class ATPartCrossInline(ATPartRelationInline):
    relation_type = ATPartRelationTypeChoices.CROSS
    verbose_name = 'Кросс'
    verbose_name_plural = 'Кроссы (AT)'


class ATPartReplaceInline(ATPartRelationInline):
    relation_type = ATPartRelationTypeChoices.REPLACE
    verbose_name = 'Замена'
    verbose_name_plural = 'Замены (AT)'


class ATPartRelatedInline(ATPartRelationInline):
    relation_type = ATPartRelationTypeChoices.RELATED
    verbose_name = 'Связанный товар'
    verbose_name_plural = 'Связанные товары (AT)'


class ATPartByPartTypeInline(ReadOnlyTabularInlineModelAdmin):
    model = ATPart
    verbose_name = 'Товар'
    verbose_name_plural = 'Товары этого типа'
    fields = ('id', 'brand', 'vendor_id', 'vendor_code', 'name', 'unit')
    readonly_fields = fields
    show_change_link = True
    per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('brand')


class ATPropertyByKeyInline(ReadOnlyTabularInlineModelAdmin):
    model = ATProperty
    verbose_name = 'Свойство товара'
    verbose_name_plural = 'Свойства товаров этого типа'
    fields = ('id', 'part', 'value', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True
    per_page = 25

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('part', 'part__brand', 'part__part_type')


class ATPropertyValueMappingInline(TabularInline):
    model = ATPropertyValueMapping
    verbose_name = 'Маппинг значения'
    verbose_name_plural = 'Маппинги значений'
    fields = ('source_value', 'source_value_normalized', 'attribute_choice', 'is_active', 'updated_at')
    readonly_fields = ('source_value_normalized', 'updated_at')
    autocomplete_fields = ('attribute_choice',)
    extra = 0
    show_change_link = True
    per_page = 25
    _parent_obj: ATPropertyKey | None = None

    def get_formset(self, request, obj=None, **kwargs):
        self._parent_obj = obj
        return super().get_formset(request, obj, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'attribute_choice':
            queryset = AttributeChoice.objects.select_related('attribute')
            if self._parent_obj and self._parent_obj.attribute_id:
                queryset = queryset.filter(attribute_id=self._parent_obj.attribute_id)
            kwargs['queryset'] = queryset

        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(ATWarehouse)
class ATWarehouseAdmin(SupplierWarehouseAdmin, ReadOnlyModelAdmin, ImportExportMixin):
    stock_model = ATStock
    list_display = (
        'id',
        'name',
        'legend',
        'warehouse',
        'stock_count',
        'for_stocks',
        'for_realization',
        'for_delivery',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    list_filter = (WarehouseNotEmptyFilter, 'for_stocks', 'for_realization', 'for_delivery', 'is_active')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'legend', 'warehouse__name', 'warehouse__seller_branch__seller__name')
    fieldsets = (
        ('Склад AutoTrade', {'fields': (('name', 'legend'), 'warehouse')}),
        ('Назначение', {'fields': (('for_stocks', 'for_realization', 'for_delivery'),)}),
        ('Сводка', {'fields': ('stock_count',)}),
        SYSTEM_FIELDSET,
    )


@admin.register(ATBrand)
class ATBrandAdmin(SupplierBrandAdmin, ReadOnlyModelAdmin, ImportExportMixin):
    product_model = ATPart
    list_display = ('id', 'name', 'brand', 'product_count', 'has_image', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'description', 'brand__name')

    fieldsets = (
        ('Бренд AutoTrade', {'fields': ('name', 'description', 'image')}),
        ('Связь с каталогом', {'fields': ('brand',)}),
        ('Сводка', {'fields': ('product_count',)}),
        SYSTEM_FIELDSET,
    )

    @admin.display(description='Есть логотип', boolean=True, ordering='image')
    def has_image(self, obj: ATBrand) -> bool:
        return bool(obj.image)


@admin.register(ATPartType)
class ATPartTypeAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'catalog_category', 'part_count')
    list_display = (
        'id',
        'name',
        'part_type',
        'catalog_category',
        'part_count',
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

    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'name',
        'part_type__name',
        'part_type__slug',
        'part_type__category__name',
        'part_type__category__slug',
    )

    list_editable = ('part_type',)
    fieldsets = (
        ('Тип детали AutoTrade', {'fields': ('name',)}),
        ('Связь с каталогом', {'fields': ('part_type', 'catalog_category')}),
        ('Сводка', {'fields': ('part_count',)}),
        SYSTEM_FIELDSET,
    )
    inlines = (ATPartByPartTypeInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(part_total=related_count(ATPart, field_name='part_type_id'))
        )

    @admin.display(description='Категория каталога', ordering='part_type__category__name')
    def catalog_category(self, obj: ATPartType):
        return obj.part_type.category if obj.part_type_id else None

    @admin.display(description='Товаров', ordering='part_total')
    def part_count(self, obj: ATPartType):
        return getattr(obj, 'part_total', 0)


@admin.register(ATUnit)
class ATUnitAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'part_count')
    list_display = ('id', 'name', 'unit', 'part_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (UnitNotEmptyFilter, ('unit', AutocompleteSelectMultipleFilter), 'is_active')

    list_select_related = ('unit',)
    autocomplete_fields = list_select_related

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'unit__name', 'unit__symbol')

    list_editable = ('unit',)
    fieldsets = (
        ('Единица AutoTrade', {'fields': ('name',)}),
        ('Связь с каталогом', {'fields': ('unit',)}),
        ('Сводка', {'fields': ('part_count',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(part_total=related_count(ATPart, field_name='unit_id'))
        )

    @admin.display(description='Товаров', ordering='part_total')
    def part_count(self, obj: ATUnit):
        return getattr(obj, 'part_total', 0)


@admin.register(ATCountry)
class ATCountryAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'part_count')
    list_display = ('id', 'name', 'attribute_choice', 'part_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (AttributeChoiceNotEmptyFilter, ('attribute_choice', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('attribute_choice', 'attribute_choice__attribute')
    autocomplete_fields = ('attribute_choice',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'attribute_choice__value', 'attribute_choice__attribute__name')
    list_editable = ('attribute_choice',)
    fieldsets = (
        ('Страна AutoTrade', {'fields': ('name',)}),
        ('Связь с каталогом', {'fields': ('attribute_choice',)}),
        ('Сводка', {'fields': ('part_count',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(part_total=related_count(ATPart, field_name='country_of_origin_id'))
        )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'attribute_choice':
            kwargs['queryset'] = AttributeChoice.objects.filter(
                attribute__name='Страна',
                attribute__data_type=DataTypeChoices.ENUM,
            ).select_related('attribute')

        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.display(description='Товаров', ordering='part_total')
    def part_count(self, obj: ATCountry):
        return getattr(obj, 'part_total', 0)


@admin.register(ATMark)
class ATMarkAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'model_count', 'car_count')
    list_display = ('id', 'name', 'vehicle_mark', 'model_count', 'car_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (VehicleMarkNotEmptyFilter, ('vehicle_mark', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('vehicle_mark',)
    autocomplete_fields = ('vehicle_mark',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'vehicle_mark__name')
    list_editable = ('vehicle_mark',)
    fieldsets = (
        ('Марка AutoTrade', {'fields': ('name',)}),
        ('Связь с каталогом авто', {'fields': ('vehicle_mark',)}),
        ('Сводка', {'fields': (('model_count', 'car_count'),)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                model_total=related_count(ATModel, field_name='mark_id'),
                car_total=related_count(ATCar, field_name='mark_id'),
            )
        )

    @admin.display(description='Моделей', ordering='model_total')
    def model_count(self, obj: ATMark):
        return getattr(obj, 'model_total', 0)

    @admin.display(description='Авто', ordering='car_total')
    def car_count(self, obj: ATMark):
        return getattr(obj, 'car_total', 0)


@admin.register(ATModel)
class ATModelAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'car_count')
    list_display = ('id', 'mark', 'name', 'vehicle_model', 'car_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (
        VehicleModelNotEmptyFilter,
        ATModelMarkVehicleMarkNotEmptyFilter,
        ('mark', AutocompleteSelectMultipleFilter),
        ('vehicle_model', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = ('mark', 'mark__vehicle_mark', 'vehicle_model')
    autocomplete_fields = ('mark', 'vehicle_model')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'mark__name', 'vehicle_model__name')
    list_editable = ('vehicle_model',)
    fieldsets = (
        ('Модель AutoTrade', {'fields': ('mark', 'name')}),
        ('Связь с каталогом авто', {'fields': ('vehicle_model',)}),
        ('Сводка', {'fields': ('car_count',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(car_total=related_count(ATCar, field_name='model_id'))
        )

    @admin.display(description='Авто', ordering='car_total')
    def car_count(self, obj: ATModel):
        return getattr(obj, 'car_total', 0)


@admin.register(ATBodyType)
class ATBodyTypeAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'car_count')
    list_display = ('id', 'name', 'body_type', 'car_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = (BodyTypeNotEmptyFilter, ('body_type', AutocompleteSelectMultipleFilter), 'is_active')
    list_select_related = ('body_type',)
    autocomplete_fields = ('body_type',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'body_type__name')
    list_editable = ('body_type',)
    fieldsets = (
        ('Тип кузова AutoTrade', {'fields': ('name',)}),
        ('Связь с каталогом авто', {'fields': ('body_type',)}),
        ('Сводка', {'fields': ('car_count',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(car_total=related_count(ATCar, 'body_type_id'))
        )

    @admin.display(description='Авто', ordering='car_total')
    def car_count(self, obj: ATBodyType):
        return getattr(obj, 'car_total', 0)


@admin.register(ATCar)
class ATCarAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'part_count', 'has_photos')
    list_display = (
        'id',
        'mark',
        'model',
        'body_type',
        'extra_name',
        'vehicle_generation',
        'vehicle_body',
        'generation',
        'restyling',
        'year_from',
        'year_to',
        'part_count',
        'has_photos',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id', 'extra_name')

    list_filter = (
        VehicleGenerationNotEmptyFilter,
        VehicleBodyNotEmptyFilter,
        ('mark', AutocompleteSelectMultipleFilter),
        ('model', AutocompleteSelectMultipleFilter),
        ('body_type', AutocompleteSelectMultipleFilter),
        ('vehicle_generation', AutocompleteSelectMultipleFilter),
        ('vehicle_body', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = (
        'mark',
        'mark__vehicle_mark',
        'model',
        'model__vehicle_model',
        'body_type',
        'body_type__body_type',
        'vehicle_generation',
        'vehicle_generation__model',
        'vehicle_generation__model__mark',
        'vehicle_body',
        'vehicle_body__body_type',
    )
    autocomplete_fields = ('mark', 'model', 'body_type', 'vehicle_generation', 'vehicle_body')
    autocomplete_depends_on = {
        'model': 'mark',
        'vehicle_body': 'vehicle_generation',
    }
    list_editable = ('vehicle_generation', 'vehicle_body')

    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'extra_name',
        'mark__name',
        'model__name',
        'body_type__name',
        'vehicle_generation__name',
        'vehicle_body__code',
        'generation',
        'restyling',
    )
    fieldsets = (
        (
            'Автомобиль AutoTrade',
            {'fields': (('mark', 'model'), 'body_type', 'extra_name', ('generation', 'restyling'))},
        ),
        ('Годы', {'fields': (('year_from', 'year_to'),)}),
        ('Связь с каталогом авто', {'fields': (('vehicle_generation', 'vehicle_body'),)}),
        ('Фото', {'classes': ('collapse',), 'fields': ('has_photos', 'photos')}),
        ('Сводка', {'fields': ('part_count',)}),
        SYSTEM_FIELDSET,
    )
    inlines = (ATPartByApplicabilityInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(part_total=related_count(ATPart.applicability.through, 'atcar_id'))
        )

    @admin.display(description='Есть фото', boolean=True, ordering='photos')
    def has_photos(self, obj: ATCar) -> bool:
        return bool(obj.photos)

    @admin.display(description='Товаров', ordering='part_total')
    def part_count(self, obj: ATCar):
        return getattr(obj, 'part_total', 0)


@admin.register(ATPartRelation)
class ATPartRelationAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'relation_type', 'from_part', 'to_part', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)
    list_filter = ('relation_type', 'is_active')
    list_select_related = ('from_part', 'from_part__brand', 'to_part', 'to_part__brand')
    search_fields = (
        '=from_part__id',
        '=to_part__id',
        'from_part__name',
        'from_part__vendor_code',
        'from_part__brand__name',
        'to_part__name',
        'to_part__vendor_code',
        'to_part__brand__name',
    )


@admin.register(ATPart)
class ATPartAdmin(ReadOnlyModelAdmin):
    readonly_fields = (
        *SYSTEM_FIELDS,
        'stock_count',
        'property_count',
        'applicability_count',
        'image_count',
        'cross_count',
        'replace_count',
        'related_count',
    )
    list_display = (
        'id',
        'brand',
        'part_type',
        'name',
        'vendor_id',
        'vendor_code',
        'unit',
        'country_of_origin',
        'stock_count',
        'property_count',
        'applicability_count',
        'image_count',
        'cross_count',
        'replace_count',
        'related_count',
        'has_catalog_product',
        'discounted',
        'applicability_exists',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id', 'name')

    list_filter = (
        ('brand', AutocompleteSelectMultipleFilter),
        ('part_type', AutocompleteSelectMultipleFilter),
        ('unit', AutocompleteSelectMultipleFilter),
        ('country_of_origin', AutocompleteSelectMultipleFilter),
        CatalogProductNotEmptyFilter,
        'discounted',
        'applicability_exists',
        'is_active',
    )

    list_select_related = (
        'brand',
        'brand__brand',
        'part_type',
        'part_type__part_type',
        'part_type__part_type__category',
        'unit',
        'unit__unit',
        'country_of_origin',
        'product',
        'product__seller',
    )
    autocomplete_fields = ('brand', 'part_type', 'unit', 'country_of_origin', 'product')

    date_hierarchy = 'created_at'
    search_fields = ('=vendor_code', '=vendor_id', 'brand__name', 'name')
    fieldsets = (
        ('Товар AutoTrade', {'fields': ('name', ('vendor_id', 'vendor_code'), 'description')}),
        ('Классификация', {'fields': (('brand', 'part_type'), ('unit', 'country_of_origin'))}),
        ('Флаги', {'fields': (('discounted', 'applicability_exists'),)}),
        ('Связь с каталогом', {'fields': ('product',)}),
        ('Фото', {'classes': ('collapse',), 'fields': ('image_count', 'image_urls')}),
        (
            'Сводка',
            {
                'fields': (
                    ('stock_count', 'property_count', 'applicability_count'),
                    ('cross_count', 'replace_count', 'related_count'),
                )
            },
        ),
        SYSTEM_FIELDSET,
    )
    inlines = (
        ATStockByPartInline,
        ATPropertyByPartInline,
        ATApplicabilityByPartInline,
        ATPartCrossInline,
        ATPartReplaceInline,
        ATPartRelatedInline,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                stock_total=related_count(ATStock, 'part_id'),
                property_total=related_count(ATProperty, 'part_id'),
                applicability_total=related_count(ATPart.applicability.through, 'atpart_id'),
                cross_total=related_count(
                    ATPartRelation, 'from_part_id', relation_type=ATPartRelationTypeChoices.CROSS
                ),
                replace_total=related_count(
                    ATPartRelation, 'from_part_id', relation_type=ATPartRelationTypeChoices.REPLACE
                ),
                related_total=related_count(
                    ATPartRelation, 'from_part_id', relation_type=ATPartRelationTypeChoices.RELATED
                ),
            )
        )

    @admin.display(description='В каталоге', boolean=True, ordering='product_id')
    def has_catalog_product(self, obj: ATPart) -> bool:
        return obj.product_id is not None

    @admin.display(description='Остатков', ordering='stock_total')
    def stock_count(self, obj: ATPart):
        return getattr(obj, 'stock_total', 0)

    @admin.display(description='Свойств', ordering='property_total')
    def property_count(self, obj: ATPart):
        return getattr(obj, 'property_total', 0)

    @admin.display(description='Применимостей', ordering='applicability_total')
    def applicability_count(self, obj: ATPart):
        return getattr(obj, 'applicability_total', 0)

    @admin.display(description='Кроссов', ordering='cross_total')
    def cross_count(self, obj: ATPart):
        return getattr(obj, 'cross_total', 0)

    @admin.display(description='Замен', ordering='replace_total')
    def replace_count(self, obj: ATPart):
        return getattr(obj, 'replace_total', 0)

    @admin.display(description='Связанных', ordering='related_total')
    def related_count(self, obj: ATPart):
        return getattr(obj, 'related_total', 0)

    @admin.display(description='Фото')
    def image_count(self, obj: ATPart):
        return len(obj.image_urls or [])


@admin.register(ATPropertyKey)
class ATPropertyKeyAdmin(AutoTradeIntegrationFieldsAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    extra_readonly_fields = (*SYSTEM_FIELDS, 'property_count', 'mapping_count')
    list_display = (
        'id',
        'name',
        'attribute',
        'conversion_function',
        'property_count',
        'mapping_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    list_filter = (
        AttributeNotEmptyFilter,
        ('attribute', AutocompleteSelectMultipleFilter),
        'conversion_function',
        'is_active',
    )
    list_select_related = ('attribute',)
    autocomplete_fields = ('attribute',)

    date_hierarchy = 'created_at'
    search_fields = ('id', 'name', 'attribute__name')
    list_editable = ('attribute', 'conversion_function')
    fieldsets = (
        ('Свойство AutoTrade', {'fields': ('name',)}),
        ('Связь с каталогом', {'fields': ('attribute', 'conversion_function')}),
        ('Сводка', {'fields': (('property_count', 'mapping_count'),)}),
        SYSTEM_FIELDSET,
    )
    inlines = (ATPropertyValueMappingInline, ATPropertyByKeyInline)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                property_total=related_count(ATProperty, 'key_id'),
                mapping_total=related_count(ATPropertyValueMapping, 'property_key_id'),
            )
        )

    @admin.display(description='Значений', ordering='property_total')
    def property_count(self, obj: ATPropertyKey):
        return getattr(obj, 'property_total', 0)

    @admin.display(description='Маппингов', ordering='mapping_total')
    def mapping_count(self, obj: ATPropertyKey):
        return getattr(obj, 'mapping_total', 0)


@admin.register(ATPropertyValueMapping)
class ATPropertyValueMappingAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'property_key',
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
        ('property_key', AutocompleteSelectMultipleFilter),
        ('property_key__attribute', AutocompleteSelectMultipleFilter),
        ('attribute_choice', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = ('property_key', 'property_key__attribute', 'attribute_choice', 'attribute_choice__attribute')
    autocomplete_fields = ('property_key', 'attribute_choice')
    search_fields = (
        '=id',
        'source_value',
        'source_value_normalized',
        'property_key__name',
        'property_key__attribute__name',
        'attribute_choice__value',
    )
    readonly_fields = (*SYSTEM_FIELDS, 'source_value_normalized', 'catalog_attribute')
    fieldsets = (
        ('Значение AutoTrade', {'fields': ('property_key', ('source_value', 'source_value_normalized'))}),
        ('Значение каталога', {'fields': ('catalog_attribute', 'attribute_choice')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Атрибут каталога', ordering='property_key__attribute__name')
    def catalog_attribute(self, obj: ATPropertyValueMapping):
        return obj.property_key.attribute if obj and obj.property_key_id and obj.property_key.attribute_id else None


@admin.register(ATProperty)
class ATPropertyAdmin(ReadOnlyModelAdmin):
    list_display = ('id', 'part', 'key', 'value', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('id',)

    list_filter = (
        ('part', AutocompleteSelectMultipleFilter),
        ('part__brand', AutocompleteSelectMultipleFilter),
        ('part__part_type', AutocompleteSelectMultipleFilter),
        ('key', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = ('part', 'part__brand', 'part__part_type', 'key', 'key__attribute')
    autocomplete_fields = ('part', 'key')

    date_hierarchy = 'created_at'
    search_fields = ('id', 'value', 'key__name', 'part__name', 'part__vendor_id', 'part__vendor_code')
    readonly_fields = (*SYSTEM_FIELDS, 'catalog_attribute')
    fieldsets = (
        ('Свойство товара', {'fields': ('part', ('key', 'catalog_attribute'), 'value')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Атрибут каталога', ordering='key__attribute__name')
    def catalog_attribute(self, obj: ATProperty):
        return obj.key.attribute if obj.key_id and obj.key.attribute_id else None


@admin.register(ATStock)
class ATStockAdmin(ReadOnlyModelAdmin):
    list_display = (
        'id',
        'part',
        'warehouse',
        'whole_price',
        'quantity_total',
        'quantity_packed',
        'quantity_unpacked',
        'delivery_period',
        'in_way',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)

    list_filter = (
        ('warehouse', AutocompleteSelectMultipleFilter),
        ('part', AutocompleteSelectMultipleFilter),
        ('part__brand', AutocompleteSelectMultipleFilter),
        ('part__part_type', AutocompleteSelectMultipleFilter),
        'is_active',
    )

    list_select_related = (
        'part',
        'part__brand',
        'part__part_type',
        'warehouse',
        'warehouse__warehouse',
        'warehouse__warehouse__seller_branch',
        'warehouse__warehouse__seller_branch__seller',
    )
    autocomplete_fields = ('part', 'warehouse')

    date_hierarchy = 'created_at'
    search_fields = (
        'id',
        'part__name',
        'part__vendor_id',
        'part__vendor_code',
        'part__brand__name',
        'warehouse__name',
        'warehouse__legend',
    )
    readonly_fields = (*SYSTEM_FIELDS, 'quantity_total', 'catalog_warehouse')
    fieldsets = (
        ('Остаток AutoTrade', {'fields': ('part', ('warehouse', 'catalog_warehouse'))}),
        ('Количество', {'fields': ('quantity_total', ('quantity_packed', 'quantity_unpacked'))}),
        ('Логистика', {'fields': (('delivery_period', 'in_way'),)}),
        ('Цена', {'fields': ('whole_price',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(quantity_total_value=F('quantity_packed') + F('quantity_unpacked'))
        )

    @admin.display(description='Всего', ordering='quantity_total_value')
    def quantity_total(self, obj: ATStock) -> int:
        return obj.quantity

    @admin.display(description='Склад каталога', ordering='warehouse__warehouse__name')
    def catalog_warehouse(self, obj: ATStock):
        return obj.warehouse.warehouse if obj.warehouse_id and obj.warehouse.warehouse_id else None
