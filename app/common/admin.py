import json

from django import forms
from django.db import models
from django.conf import settings
from django.contrib import admin
from django.db.models import Count, Value, OuterRef, Subquery, IntegerField
from django.utils.html import format_html
from django.template.response import TemplateResponse
from django.db.models.functions import Coalesce
from django.contrib.postgres.fields import ArrayField
from django.contrib.gis.admin.options import GeoModelAdminMixin
from django.contrib.gis.forms.widgets import OSMWidget

from djangoql.admin import DjangoQLSearchMixin
from import_export.admin import ImportExportActionModelAdmin
from django_json_widget.widgets import JSONEditorWidget

from .fields import AddressField
from .widgets import AddressWidget, YandexPointWidget

from unfold.admin import ModelAdmin, TabularInline
from unfold.utils import prettify_json
from unfold.contrib.forms.widgets import ArrayWidget, WysiwygWidget
from unfold.contrib.import_export.forms import ImportForm, SelectableFieldsExportForm


SYSTEM_FIELDS = ('id', 'created_at', 'updated_at')
SYSTEM_FIELDSET = ('Служебное', {'fields': (('id', 'is_active'), ('created_at', 'updated_at'))})
SYSTEM_TAB_FIELDSET = ('Служебное', {**SYSTEM_FIELDSET[1], 'classes': ('tab',)})


class DependentAutocompleteMixin:
    """Миксин для ModelAdmin/Inline с поддержкой зависимых autocomplete-полей

    Позволяет декларативно задать фильтрацию autocomplete по значению
    другого поля формы. Пример:

        class ProductAttributeValueInline(DependentAutocompleteMixin, TabularInline):
            autocomplete_depends_on = {
                'value_choice': 'attribute',
            }

    Для случаев, когда путь фильтрации в целевом ModelAdmin не совпадает
    с именем поля формы, можно указать кортеж (form_field, filter_path):

        autocomplete_depends_on = {
            'modification': ('generation', 'stage__generation'),
        }

    При открытии autocomplete для `value_choice` JS считает текущее
    значение поля `attribute` в той же строке и отправит его в запросе
    как `forward={"attribute": <id>}`. Сервер отфильтрует queryset
    в get_search_results целевого ModelAdmin
    """

    autocomplete_depends_on: dict[str, str | tuple[str, str]] = {}

    @staticmethod
    def _parse_depends_on(value: str | tuple[str, str]) -> tuple[str, str]:
        """Разбирает значение autocomplete_depends_on в (form_field, filter_path)"""
        if isinstance(value, tuple):
            return value
        return value, value

    def get_search_results(self, request, queryset, search_term):
        queryset, use_distinct = super().get_search_results(request, queryset, search_term)

        # Автоматически применяем forward-параметры как фильтры _id,
        # но только для autocomplete-запросов (определяется по наличию field_name).
        # Обычные changelist-запросы (с параметром q) пропускаем.
        if not request.GET.get('field_name'):
            return queryset, use_distinct

        known_params = {'term', 'page', 'app_label', 'model_name', 'field_name', 'forward', '_'}
        forward_filters = {}
        try:
            forward_data = json.loads(request.GET.get('forward') or '{}')
        except json.JSONDecodeError:
            forward_data = {}
        if not isinstance(forward_data, dict):
            forward_data = {}

        for key, value in forward_data.items():
            if value:
                forward_filters[key + '_id'] = value

        for key, value in request.GET.items():
            if key not in known_params and value:
                forward_filters[key + '_id'] = value

        if forward_filters:
            queryset = queryset.filter(**forward_filters)
            use_distinct = True

        return queryset, use_distinct

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        formfield = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name in self.autocomplete_depends_on:
            form_field, filter_path = self._parse_depends_on(self.autocomplete_depends_on[db_field.name])
            widget = formfield.widget
            # data-depends-on — имя поля в форме, откуда JS читает значение
            widget.attrs['data-depends-on'] = form_field
            # data-forward-field — ключ в JSON forward, если отличается от form_field
            if form_field != filter_path:
                widget.attrs['data-forward-field'] = filter_path
        return formfield

    @property
    def media(self):
        media = super().media
        media += forms.Media(js=('common/js/dependent_autocomplete.js',))
        return media


class BaseTabularInline(DependentAutocompleteMixin, TabularInline):
    """Базовый TabularInline с поддержкой зависимых autocomplete-полей"""


class BaseModelAdmin(DependentAutocompleteMixin, DjangoQLSearchMixin, GeoModelAdminMixin, ModelAdmin):
    """Базовая админка для всех моделей"""

    gis_widget_kwargs = {
        'attrs': {
            'display_raw': settings.DEBUG,  # Включение отладочной информации по точкам
        }
    }

    @property
    def gis_widget(self):
        return YandexPointWidget if settings.YANDEX_MAPS_USE else OSMWidget

    djangoql_completion_enabled_by_default = False

    list_filter_submit = True  # Включаем кнопку для применения фильтров

    # Переопределяем стандартные виджеты
    formfield_overrides = {
        ArrayField: {'widget': ArrayWidget},
        models.JSONField: {'widget': JSONEditorWidget(mode='view')},
        models.TextField: {'widget': WysiwygWidget},
        AddressField: {'widget': AddressWidget},
    }

    class Media:
        css = {'all': ('unfold/css/fix-gis-widget.css',)}

    @staticmethod
    def format_readonly_json(value, encoder):
        def unicode_encoder(**kwargs):
            kwargs['ensure_ascii'] = False
            return (encoder or json.JSONEncoder)(**kwargs)

        highlighted = prettify_json(value, unicode_encoder)
        if highlighted is not None:
            return highlighted

        return format_html(
            '<pre style="white-space: pre-wrap; overflow-wrap: anywhere;">{}</pre>',
            json.dumps(value, ensure_ascii=False, indent=4, sort_keys=True, cls=encoder),
        )

    def render_admin_page(self, request, template_name, context):
        """Готовим контекст кастомной страницы после проверки прав в её обработчике"""
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            template_name,
            context={**self.admin_site.each_context(request), 'opts': self.model._meta, **context},
        )


class ReadOnlyModelAdmin(BaseModelAdmin):
    """Админка запрещающий создание, изменение и удаление объектов в админке"""

    def get_actions(self, request):
        actions = super().get_actions(request)

        # Если нет прав на удаление - удаляем action delete_selected (если присутствует)
        if not self.has_delete_permission(request):
            actions.pop('delete_selected', None)

        return actions

    def has_add_permission(self, *args, **kwargs):
        return False

    def has_change_permission(self, *args, **kwargs):
        return False

    def has_delete_permission(self, *args, **kwargs):
        return False


class ReadOnlyTabularInlineModelAdmin(TabularInline):
    """Админка запрещающий создание, изменение и удаление связанных объектов в админке"""

    extra = 0  # Раз добавлять нельзя

    def has_add_permission(self, *args, **kwargs):
        return False

    def has_change_permission(self, *args, **kwargs):
        return False

    def has_delete_permission(self, *args, **kwargs):
        return False


class SortableInlineMixin:
    """Настройки Unfold для inline-моделей с полем sort_order"""

    ordering_field = 'sort_order'
    hide_ordering_field = True


class ImportExportMixin(ImportExportActionModelAdmin):
    import_form_class = ImportForm
    export_form_class = SelectableFieldsExportForm

    def has_import_permission(self, request):
        return request.user.is_superuser  # Разрешаем только суперпользователям


class EditableIntegrationFieldsMixin:
    """Разрешаем руками проставлять только связи с внутренними справочниками."""

    list_editable = ()

    def has_change_permission(self, request, obj=None):
        """Разрешаем редактирование связей по правам модели, в том числе в read-only админках"""
        return ModelAdmin.has_change_permission(self, request, obj)

    def get_readonly_fields(self, request, obj=None):
        all_editable_fields: list[str] = [
            f.name for f in self.model._meta.get_fields() if f.editable and not f.auto_created
        ]
        editable_fields: tuple[str] = getattr(self, 'list_editable', ())

        return [field for field in all_editable_fields if field not in editable_fields]


class RelatedObjectNotEmptyFilter(admin.SimpleListFilter):
    title = 'Есть связь'
    parameter_name = 'related_object_not_empty'
    field_name = ''

    def lookups(self, request, model_admin):
        return ('yes', 'Да'), ('no', 'Нет')

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(**{f'{self.field_name}__isnull': False})
        if self.value() == 'no':
            return queryset.filter(**{f'{self.field_name}__isnull': True})
        return queryset


def related_count(model, field_name: str, **filters):
    queryset = (
        model.objects.filter(**{field_name: OuterRef('pk')}, **filters)
        .order_by()
        .values(field_name)
        .annotate(total=Count('pk'))
        .values('total')[:1]
    )
    return Coalesce(Subquery(queryset, output_field=IntegerField()), Value(0), output_field=IntegerField())
