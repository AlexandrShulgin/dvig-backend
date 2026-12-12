from django.contrib import admin
from django.utils.html import format_html

from common.admin import BaseModelAdmin, SYSTEM_FIELDSET, BaseTabularInline

from .models import AvitoField, AvitoCategory, AvitoPartTypeMapping

from treebeard.admin import TreeAdmin
from treebeard.forms import movenodeform_factory


class AvitoFieldInline(BaseTabularInline):
    model = AvitoField
    extra = 0
    fields = ('tag', 'label', 'field_type', 'is_required', 'values_link', 'is_active')
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(AvitoCategory)
class AvitoCategoryAdmin(TreeAdmin, BaseModelAdmin):
    form = movenodeform_factory(AvitoCategory)
    change_list_template = 'admin/tree_change_list.html'

    list_display = ('id', 'name_display', 'show_fields', 'is_active', 'updated_at')
    list_display_links = ('name_display',)
    list_filter = ('show_fields', 'is_active')
    search_fields = ('=id', 'name', 'full_name')
    readonly_fields = (
        'id',
        'full_name',
        'show_fields',
        'is_support_rus_label',
        'raw_data',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        ('Категория', {'fields': ('name', 'slug', 'full_name', 'show_fields', 'is_support_rus_label')}),
        ('Сырые данные', {'classes': ('collapse',), 'fields': ('raw_data',)}),
        SYSTEM_FIELDSET,
    )
    inlines = (AvitoFieldInline,)
    list_per_page = 10_000

    @admin.display(description='Название')
    def name_display(self, obj):
        return format_html('<div style="padding-left:{}px">{}</div>', obj.depth * 20, obj.name)


@admin.register(AvitoField)
class AvitoFieldAdmin(BaseModelAdmin):
    list_display = ('tag', 'label', 'category', 'parent', 'field_type', 'is_required', 'is_active')
    list_filter = ('is_required', 'field_type', 'is_active')
    search_fields = ('tag', 'label', 'category__name', 'category__full_name')
    autocomplete_fields = ('category', 'parent')
    readonly_fields = ('raw_data', 'created_at', 'updated_at')


@admin.register(AvitoPartTypeMapping)
class AvitoPartTypeMappingAdmin(BaseModelAdmin):
    list_display = ('source_name', 'avito_category', 'require_compatible_cars', 'is_active', 'updated_at')
    list_filter = ('require_compatible_cars', 'is_active')
    search_fields = ('catalog_category__name', 'part_type__name', 'avito_category__name', 'avito_category__full_name')
    autocomplete_fields = ('catalog_category', 'part_type', 'avito_category')
    readonly_fields = ('created_at', 'updated_at')

    @admin.display(description='Источник')
    def source_name(self, obj):
        return obj.part_type or obj.catalog_category
