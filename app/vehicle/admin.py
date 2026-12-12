from django.contrib import admin
from django.utils.html import format_html

from common.admin import (
    related_count,
    SYSTEM_FIELDS,
    BaseModelAdmin,
    SYSTEM_FIELDSET,
    ImportExportMixin,
    ReadOnlyModelAdmin,
    ReadOnlyTabularInlineModelAdmin,
)

from .models import (
    Body,
    Mark,
    Model,
    Engine,
    Region,
    BodyType,
    Generation,
    Modification,
    BodyCodeAlias,
    Complectation,
    GenerationStage,
    GenerationFamilyCode,
)

from unfold.decorators import display
from unfold.contrib.filters.admin import AutocompleteSelectMultipleFilter


DROM_BASE_URL = 'https://www.drom.ru'


class VehicleCatalogAdminMixin:
    list_per_page = 50
    list_max_show_all = 200

    @admin.display(description='Источник')
    def source_link(self, obj):
        source_url = getattr(obj, 'source_url', '')
        if not source_url:
            return '-'

        href = f'{DROM_BASE_URL}{source_url}' if source_url.startswith('/') else source_url
        return format_html('<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>', href, source_url)


class GenerationStageInline(ReadOnlyTabularInlineModelAdmin):
    model = GenerationStage
    fields = ('drom_id', 'region', 'name', 'is_restyling', 'from_year', 'to_year', 'is_active')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('region')


class ModelInline(ReadOnlyTabularInlineModelAdmin):
    model = Model
    fields = ('id', 'name', 'slug', 'generation_count', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(generation_total=related_count(Generation, 'model_id'))

    @display(description='Поколений', ordering='generation_total')
    def generation_count(self, obj):
        return obj.generation_total


class GenerationInline(ReadOnlyTabularInlineModelAdmin):
    model = Generation
    fields = ('id', 'name', 'number', 'years_display', 'stage_count', 'body_count', 'is_active')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related('stages')
            .annotate(
                stage_total=related_count(GenerationStage, 'generation_id'),
                body_total=related_count(Body, 'generation_id'),
            )
        )

    @display(description='Годы')
    def years_display(self, obj):
        return obj.years_of_production

    @display(description='Периодов', ordering='stage_total')
    def stage_count(self, obj):
        return obj.stage_total

    @display(description='Кузовов', ordering='body_total')
    def body_count(self, obj):
        return obj.body_total


class GenerationFamilyCodeInline(ReadOnlyTabularInlineModelAdmin):
    model = GenerationFamilyCode
    fields = ('id', 'code', 'slug', 'is_active')
    readonly_fields = fields
    show_change_link = True


class BodyInline(ReadOnlyTabularInlineModelAdmin):
    model = Body
    fields = ('id', 'code_display', 'body_type', 'family_code', 'alias_count', 'modification_count', 'is_active')
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('body_type', 'family_code')
            .annotate(
                alias_total=related_count(BodyCodeAlias, 'body_id'),
                modification_total=related_count(Modification, 'body_id'),
            )
        )

    @display(description='Код кузова', ordering='code')
    def code_display(self, obj):
        return obj.public_code or '-'

    @display(description='Модификаций', ordering='modification_total')
    def modification_count(self, obj):
        return obj.modification_total

    @display(description='Алиасов', ordering='alias_total')
    def alias_count(self, obj):
        return obj.alias_total


class BodyCodeAliasInline(ReadOnlyTabularInlineModelAdmin):
    model = BodyCodeAlias
    fields = ('id', 'raw_code', 'normalized_code', 'is_primary', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True


class ModificationInline(ReadOnlyTabularInlineModelAdmin):
    model = Modification
    fields = (
        'id',
        'stage_display',
        'engine',
        'transmission',
        'transmission_steps',
        'drive',
        'power_hp',
        'complectation_count',
        'is_active',
    )
    readonly_fields = fields
    show_change_link = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related('stage', 'stage__region', 'engine')
            .annotate(complectation_total=related_count(Complectation, 'modification_id'))
        )

    @display(description='Период')
    def stage_display(self, obj):
        stage = obj.stage
        years = f'{stage.from_year} - {stage.to_year or "н.в."}'
        name = f' / {stage.name}' if stage.name else ''
        return f'{stage.region.name}{name} / {years}'

    @display(description='Комплектаций', ordering='complectation_total')
    def complectation_count(self, obj):
        return obj.complectation_total


class ComplectationInline(ReadOnlyTabularInlineModelAdmin):
    model = Complectation
    fields = ('id', 'drom_id', 'name', 'is_active', 'updated_at')
    readonly_fields = fields
    show_change_link = True


@admin.register(Region)
class RegionAdmin(VehicleCatalogAdminMixin, ReadOnlyModelAdmin, ImportExportMixin):
    list_display = ('id', 'code', 'name', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('code',)
    list_filter = ('is_active',)
    search_fields = ('code', 'name')
    readonly_fields = SYSTEM_FIELDS
    fieldsets = (
        ('Регион', {'fields': ('code', 'name')}),
        SYSTEM_FIELDSET,
    )


@admin.register(BodyType)
class BodyTypeAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = ('id', 'name', 'doors', 'is_commercial', 'body_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    list_filter = ('is_commercial', 'is_active')
    search_fields = ('name',)
    readonly_fields = (*SYSTEM_FIELDS, 'body_count')
    fieldsets = (
        ('Тип кузова', {'fields': (('name', 'doors'), 'image')}),
        ('Классификация', {'fields': ('is_commercial',)}),
        (
            'Служебное',
            {'classes': ('collapse',), 'fields': ('id', 'body_count', 'is_active', 'created_at', 'updated_at')},
        ),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(body_total=related_count(Body, 'body_type_id'))

    @display(description='Кузовов', ordering='body_total')
    def body_count(self, obj):
        return obj.body_total


@admin.register(Mark)
class MarkAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'drom_id',
        'name',
        'slug',
        'sort_order',
        'is_domestic',
        'model_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_editable = ('sort_order',)
    list_filter = ('is_domestic', 'is_active')
    search_fields = ('=id', '=drom_id', 'name', 'slug', 'source_url')
    ordering = ('sort_order', 'id')
    fieldsets = (
        ('Марка', {'fields': (('name', 'slug'), 'image', ('is_domestic', 'sort_order'))}),
        ('Источник', {'classes': ('collapse',), 'fields': ('drom_id', 'source_url', 'source_link')}),
        (
            'Служебное',
            {'classes': ('collapse',), 'fields': ('id', 'model_count', 'is_active', 'created_at', 'updated_at')},
        ),
    )
    readonly_fields = (*SYSTEM_FIELDS, 'drom_id', 'source_url', 'source_link', 'model_count')
    inlines = (ModelInline,)

    list_per_page = 500

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(model_total=related_count(Model, 'mark_id'))

    @display(description='Моделей', ordering='model_total')
    def model_count(self, obj):
        return obj.model_total


@admin.register(Model)
class ModelAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'mark',
        'name',
        'slug',
        'generation_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        ('mark', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('mark',)
    search_fields = ('=id', 'mark__name', 'name', 'slug', 'source_url')
    autocomplete_fields = ('mark',)
    fieldsets = (
        ('Модель', {'fields': ('mark', ('name', 'slug'))}),
        ('Источник', {'classes': ('collapse',), 'fields': ('source_url', 'source_link')}),
        (
            'Служебное',
            {'classes': ('collapse',), 'fields': ('id', 'generation_count', 'is_active', 'created_at', 'updated_at')},
        ),
    )
    readonly_fields = (*SYSTEM_FIELDS, 'source_url', 'source_link', 'generation_count')
    inlines = (GenerationInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(generation_total=related_count(Generation, 'model_id'))
        )

    @display(description='Поколений', ordering='generation_total')
    def generation_count(self, obj):
        return obj.generation_total


@admin.register(Generation)
class GenerationAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'model',
        'name',
        'number',
        'years_display',
        'stage_count',
        'body_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        ('model__mark', AutocompleteSelectMultipleFilter),
        ('model', AutocompleteSelectMultipleFilter),
        'number',
        'is_active',
    )
    list_select_related = ('model', 'model__mark')
    search_fields = ('=id', 'model__mark__name', 'model__name', 'name', 'slug')
    autocomplete_fields = ('model',)
    fieldsets = (
        ('Поколение', {'fields': ('model', ('name', 'number'), 'slug')}),
        ('Сводка', {'fields': ('years_display', 'stage_count', 'body_count')}),
        SYSTEM_FIELDSET,
    )
    readonly_fields = (*SYSTEM_FIELDS, 'years_display', 'stage_count', 'body_count')
    inlines = (GenerationStageInline, GenerationFamilyCodeInline, BodyInline)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .prefetch_related('stages')
            .annotate(
                stage_total=related_count(GenerationStage, 'generation_id'),
                body_total=related_count(Body, 'generation_id'),
            )
        )

    @display(description='Годы')
    def years_display(self, obj):
        return obj.years_of_production

    @display(description='Периодов', ordering='stage_total')
    def stage_count(self, obj):
        return obj.stage_total

    @display(description='Кузовов', ordering='body_total')
    def body_count(self, obj):
        return obj.body_total


@admin.register(GenerationStage)
class GenerationStageAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'drom_id',
        'generation',
        'region',
        'name',
        'is_restyling',
        'restyling_number',
        'from_year',
        'to_year',
        'is_active',
        'updated_at',
    )
    list_display_links = ('id', 'drom_id')
    list_filter = (
        ('generation__model__mark', AutocompleteSelectMultipleFilter),
        ('generation__model', AutocompleteSelectMultipleFilter),
        ('generation', AutocompleteSelectMultipleFilter),
        ('region', AutocompleteSelectMultipleFilter),
        'is_restyling',
        'is_active',
    )
    list_select_related = ('generation', 'generation__model', 'generation__model__mark', 'region')
    search_fields = (
        '=id',
        '=drom_id',
        'source_url',
        'source_title',
        'generation__model__mark__name',
        'generation__model__name',
        'generation__name',
    )
    autocomplete_fields = ('generation', 'region')
    fieldsets = (
        (
            'Период',
            {
                'fields': (
                    'generation',
                    'region',
                    ('name', 'is_restyling', 'restyling_number'),
                    ('from_year', 'to_year'),
                )
            },
        ),
        ('Источник', {'classes': ('collapse',), 'fields': ('drom_id', 'source_url', 'source_link', 'source_title')}),
        SYSTEM_FIELDSET,
    )
    readonly_fields = (*SYSTEM_FIELDS, 'drom_id', 'source_url', 'source_link', 'source_title')


@admin.register(GenerationFamilyCode)
class GenerationFamilyCodeAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = ('id', 'generation', 'code', 'slug', 'is_active', 'updated_at')
    list_display_links = ('code',)
    list_filter = (
        ('generation__model__mark', AutocompleteSelectMultipleFilter),
        ('generation__model', AutocompleteSelectMultipleFilter),
        ('generation', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('generation', 'generation__model', 'generation__model__mark')
    search_fields = ('=id', 'code', 'slug', 'generation__model__mark__name', 'generation__model__name')
    readonly_fields = SYSTEM_FIELDS
    autocomplete_fields = ('generation',)
    fieldsets = (
        ('Код семейства', {'fields': ('generation', ('code', 'slug'))}),
        SYSTEM_FIELDSET,
    )


@admin.register(Body)
class BodyAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'generation_display',
        'code_display',
        'body_type_display',
        'family_code_display',
        'alias_count',
        'modification_count',
        'is_active',
        'updated_at',
    )
    list_display_links = ('code_display',)
    list_filter = (
        ('generation__model__mark', AutocompleteSelectMultipleFilter),
        ('generation__model', AutocompleteSelectMultipleFilter),
        ('generation', AutocompleteSelectMultipleFilter),
        ('body_type', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = ('generation', 'generation__model', 'generation__model__mark', 'body_type', 'family_code')
    search_fields = (
        '=id',
        'code',
        'slug',
        'code_aliases__raw_code',
        'code_aliases__normalized_code',
        'description',
        'family_code__code',
        'body_type__name',
        'generation__name',
        'generation__model__mark__name',
        'generation__model__name',
    )
    autocomplete_fields = ('generation', 'family_code', 'body_type')
    autocomplete_depends_on = {
        'family_code': 'generation',
    }
    fieldsets = (
        ('Кузов', {'fields': ('generation', ('body_type', 'family_code'), ('code_display', 'code'), 'slug')}),
        ('Описание', {'fields': ('description',)}),
        ('Импорт', {'classes': ('collapse',), 'fields': ('is_code_synthetic',)}),
        (
            'Служебное',
            {
                'classes': ('collapse',),
                'fields': ('id', 'alias_count', 'modification_count', 'is_active', 'created_at', 'updated_at'),
            },
        ),
    )
    readonly_fields = (*SYSTEM_FIELDS, 'code_display', 'is_code_synthetic', 'alias_count', 'modification_count')
    inlines = (BodyCodeAliasInline, ModificationInline)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                alias_total=related_count(BodyCodeAlias, 'body_id'),
                modification_total=related_count(Modification, 'body_id'),
            )
        )

    @display(description='Поколение', ordering='generation__model__name')
    def generation_display(self, obj):
        model = obj.generation.model
        return f'{model.mark.name} {model.name} {obj.generation.name}'

    @display(description='Код кузова', ordering='code')
    def code_display(self, obj):
        return obj.public_code or '-'

    @display(description='Тип кузова', ordering='body_type__name')
    def body_type_display(self, obj):
        return obj.body_type.full_name

    @display(description='Семейство', ordering='family_code__code')
    def family_code_display(self, obj):
        return obj.family_code.code if obj.family_code_id else ''

    @display(description='Модификаций', ordering='modification_total')
    def modification_count(self, obj):
        return obj.modification_total

    @display(description='Алиасов', ordering='alias_total')
    def alias_count(self, obj):
        return obj.alias_total


@admin.register(BodyCodeAlias)
class BodyCodeAliasAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = ('id', 'raw_code', 'normalized_code', 'body_display', 'is_primary', 'is_active', 'updated_at')
    list_display_links = ('raw_code',)
    list_filter = (
        ('body__generation__model__mark', AutocompleteSelectMultipleFilter),
        ('body__generation__model', AutocompleteSelectMultipleFilter),
        ('body__generation', AutocompleteSelectMultipleFilter),
        ('body', AutocompleteSelectMultipleFilter),
        'is_primary',
        'is_active',
    )
    list_select_related = (
        'body',
        'body__generation',
        'body__generation__model',
        'body__generation__model__mark',
        'body__body_type',
    )
    search_fields = (
        '=id',
        'raw_code',
        'normalized_code',
        'body__code',
        'body__body_type__name',
        'body__generation__name',
        'body__generation__model__mark__name',
        'body__generation__model__name',
    )
    readonly_fields = SYSTEM_FIELDS
    autocomplete_fields = ('body',)
    fieldsets = (
        ('Алиас', {'fields': ('body', ('raw_code', 'normalized_code'), 'is_primary')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @display(description='Кузов', ordering='body__code')
    def body_display(self, obj):
        model = obj.body.generation.model
        return f'{model.mark.name} {model.name} {obj.body.generation.name} / {obj.body.public_code or "-"}'


@admin.register(Engine)
class EngineAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = ('id', 'code', 'volume_l', 'fuel', 'fuel_raw', 'modification_count', 'is_active', 'updated_at')
    list_display_links = ('code',)
    list_filter = ('fuel', 'is_active')
    search_fields = ('=id', 'code', 'slug', 'fuel_raw')
    fieldsets = (
        ('Двигатель', {'fields': (('code', 'slug'), ('volume_l', 'api_volume_display'), ('fuel', 'fuel_raw'))}),
        (
            'Служебное',
            {'classes': ('collapse',), 'fields': ('id', 'modification_count', 'is_active', 'created_at', 'updated_at')},
        ),
    )
    readonly_fields = (*SYSTEM_FIELDS, 'api_volume_display', 'modification_count')

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(modification_total=related_count(Modification, 'engine_id'))

    @display(description='Объём для API')
    def api_volume_display(self, obj):
        return obj.api_volume or '-'

    @display(description='Модификаций', ordering='modification_total')
    def modification_count(self, obj):
        return obj.modification_total


@admin.register(Modification)
class ModificationAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'stage_display',
        'body_display',
        'engine_display',
        'transmission',
        'transmission_steps',
        'drive',
        'power_hp',
        'complectation_count',
        'is_active',
        'updated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('stage__generation__model__mark', AutocompleteSelectMultipleFilter),
        ('stage__generation__model', AutocompleteSelectMultipleFilter),
        ('stage__generation', AutocompleteSelectMultipleFilter),
        ('body', AutocompleteSelectMultipleFilter),
        ('engine', AutocompleteSelectMultipleFilter),
        'transmission',
        'drive',
        'is_active',
    )
    list_select_related = (
        'stage',
        'stage__generation',
        'stage__generation__model',
        'stage__generation__model__mark',
        'stage__region',
        'body',
        'body__generation',
        'body__generation__model',
        'body__generation__model__mark',
        'body__body_type',
        'body__family_code',
        'engine',
    )
    search_fields = (
        '=id',
        'name',
        'engine__code',
        'body__code',
        'body__code_aliases__raw_code',
        'body__code_aliases__normalized_code',
        'body__family_code__code',
        'body__body_type__name',
        'transmission_raw',
        'drive_raw',
        'stage__generation__name',
        'stage__generation__model__mark__name',
        'stage__generation__model__name',
    )
    autocomplete_fields = ('stage', 'body', 'engine')
    fieldsets = (
        ('Связка совместимости', {'fields': ('stage', 'body', 'engine')}),
        (
            'Трансмиссия и привод',
            {'fields': (('transmission', 'transmission_steps'), 'transmission_raw', ('drive', 'drive_raw'))},
        ),
        ('Параметры', {'fields': ('name', 'power_hp')}),
        (
            'Служебное',
            {
                'classes': ('collapse',),
                'fields': ('id', 'complectation_count', 'is_active', 'created_at', 'updated_at'),
            },
        ),
    )
    readonly_fields = (*SYSTEM_FIELDS, 'transmission_raw', 'drive_raw', 'complectation_count')
    inlines = (ComplectationInline,)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(complectation_total=related_count(Complectation, field_name='modification_id'))
        )

    @display(description='Период', ordering='stage__generation__model__name')
    def stage_display(self, obj):
        stage = obj.stage
        generation = stage.generation
        model = generation.model
        years = f'{stage.from_year} - {stage.to_year or "н.в."}'
        name = f' / {stage.name}' if stage.name else ''
        return f'{model.mark.name} {model.name} {generation.name} / {stage.region.name}{name} / {years}'

    @display(description='Кузов', ordering='body__code')
    def body_display(self, obj):
        return f'{obj.body.public_code or "-"} / {obj.body.body_type.full_name}'

    @display(description='Двигатель', ordering='engine__code')
    def engine_display(self, obj):
        return obj.engine.code

    @display(description='Комплектаций', ordering='complectation_total')
    def complectation_count(self, obj):
        return obj.complectation_total


@admin.register(Complectation)
class ComplectationAdmin(VehicleCatalogAdminMixin, BaseModelAdmin, ImportExportMixin):
    list_display = (
        'id',
        'drom_id',
        'name',
        'mark_display',
        'model_display',
        'generation_display',
        'body_display',
        'engine_display',
        'is_active',
        'updated_at',
    )
    list_display_links = ('name', 'drom_id')
    list_filter = (
        ('modification__stage__generation__model__mark', AutocompleteSelectMultipleFilter),
        ('modification__stage__generation__model', AutocompleteSelectMultipleFilter),
        ('modification__stage__generation', AutocompleteSelectMultipleFilter),
        ('modification__body', AutocompleteSelectMultipleFilter),
        ('modification__engine', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = (
        'modification',
        'modification__stage',
        'modification__stage__generation',
        'modification__stage__generation__model',
        'modification__stage__generation__model__mark',
        'modification__stage__region',
        'modification__body',
        'modification__body__generation',
        'modification__body__generation__model',
        'modification__body__generation__model__mark',
        'modification__body__body_type',
        'modification__engine',
    )
    search_fields = (
        '=id',
        '=drom_id',
        'name',
        'source_url',
        'modification__engine__code',
        'modification__body__code',
        'modification__body__code_aliases__raw_code',
        'modification__body__code_aliases__normalized_code',
        'modification__body__family_code__code',
        'modification__body__body_type__name',
        'modification__stage__generation__name',
        'modification__stage__generation__model__mark__name',
        'modification__stage__generation__model__name',
    )
    autocomplete_fields = ('modification',)
    fieldsets = (
        ('Комплектация', {'fields': ('modification', 'name')}),
        ('Источник', {'classes': ('collapse',), 'fields': ('drom_id', 'source_url', 'source_link')}),
        ('Характеристики', {'classes': ('collapse',), 'fields': ('specifications',)}),
        SYSTEM_FIELDSET,
    )
    readonly_fields = (*SYSTEM_FIELDS, 'drom_id', 'source_url', 'source_link')

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @display(description='Марка')
    def mark_display(self, obj):
        return obj.modification.stage.generation.model.mark.name

    @display(description='Модель')
    def model_display(self, obj):
        return obj.modification.stage.generation.model.name

    @display(description='Поколение')
    def generation_display(self, obj):
        return obj.modification.stage.generation.name

    @display(description='Кузов')
    def body_display(self, obj):
        return obj.modification.body.public_code or '-'

    @display(description='Двигатель')
    def engine_display(self, obj):
        return obj.modification.engine.code
