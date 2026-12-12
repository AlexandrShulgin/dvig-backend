from django import forms
from django.http import JsonResponse
from django.urls import reverse
from django.contrib import admin, messages
from django.template import loader
from django.db.models import F, Q, Case, When, Value, Exists, OuterRef
from django.utils.html import format_html
from django.core.exceptions import PermissionDenied
from django.db.models.functions import Concat, Repeat, Greatest

from common.admin import (
    related_count,
    BaseModelAdmin,
    SYSTEM_FIELDSET,
    BaseTabularInline,
    ImportExportMixin,
    SortableInlineMixin,
    SYSTEM_TAB_FIELDSET,
    ReadOnlyTabularInlineModelAdmin,
)
from suppliers.japancar.models import JCPartType
from suppliers.common.catalog_admin import get_linked_supplier_products

from .models import (
    Unit,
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
    CatalogPartTypeBatch,
    ProductAttributeValue,
    ProductVehicleFitment,
    CatalogPartTypePrediction,
    ProductVehicleFitmentSource,
    PartTypePredictionStatusChoices,
    ProductClassificationSourceChoices,
)
from .templatetags.catalog_admin_tree import tree_context

from unfold.admin import TabularInline
from unfold.widgets import UnfoldAdminSelectWidget, UnfoldAdminSelect2Widget
from unfold.contrib.filters.admin import DropdownFilter, ChoicesDropdownFilter, AutocompleteSelectMultipleFilter
from unfold.templatetags.unfold_list import result_list as unfold_result_list

from treebeard.admin import TreeAdmin
from treebeard.forms import MoveNodeForm, movenodeform_factory


@admin.register(CatalogPartTypePrediction)
class CatalogPartTypePredictionAdmin(BaseModelAdmin, ImportExportMixin):
    list_display = ('id', 'product_link', 'suggested_part_type', 'certainty', 'status', 'updated_at')
    list_filter = (('status', ChoicesDropdownFilter), ('certainty', ChoicesDropdownFilter))
    list_select_related = ('product', 'suggested_part_type')
    autocomplete_fields = ('suggested_part_type',)
    search_fields = ('product__name', 'product__sku', 'reason', 'suggested_part_type__name')
    readonly_fields = (
        'product',
        'product_link',
        'decision',
        'certainty',
        'status',
        'reason',
        'model_name',
        'input_hash',
        'taxonomy_fingerprint',
        'manual_override',
        'attempt_count',
        'next_retry_at',
        'applied_by',
        'created_at',
        'updated_at',
    )
    actions = ('apply_selected_predictions', 'cancel_selected_predictions')
    list_per_page = 5_000

    def has_import_permission(self, request):
        return False

    @admin.display(description='Товар')
    def product_link(self, obj):
        url = reverse('admin:catalog_product_change', args=(obj.product_id,))
        return format_html('<a href="{}">{}</a>', url, obj.product)

    @admin.action(description='Применить выбранные предложения')
    def apply_selected_predictions(self, request, queryset):
        from catalog.classification import apply_prediction

        applied = sum(apply_prediction(item, user=request.user) for item in queryset)
        self.message_user(request, f'Применено: {applied}', level=messages.SUCCESS)

    def has_cancel_classification_permission(self, request):
        return self.has_change_permission(request) and request.user.has_perm('catalog.change_product')

    @admin.action(permissions=['cancel_classification'], description='Отменить применение выбранных предложений')
    def cancel_selected_predictions(self, request, queryset):
        from catalog.classification import cancel_prediction

        if not self.has_cancel_classification_permission(request):
            raise PermissionDenied
        cancelled = skipped = 0
        for prediction in queryset.iterator():
            if cancel_prediction(prediction):
                cancelled += 1
            else:
                skipped += 1
        self.message_user(
            request,
            f'Отменено: {cancelled}. Пропущено: {skipped}.',
            level=messages.WARNING if skipped else messages.SUCCESS,
        )

    def save_model(self, request, obj, form, change):
        if change and 'suggested_part_type' in form.changed_data:
            obj.status = PartTypePredictionStatusChoices.SUGGESTED
            obj.manual_override = True
        super().save_model(request, obj, form, change)

    def has_add_permission(self, request):
        return False


@admin.register(CatalogPartTypeBatch)
class CatalogPartTypeBatchAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'openai_batch_id',
        'status',
        'request_count',
        'completed_count',
        'failed_count',
        'auto_apply',
        'created_at',
        'updated_at',
    )
    list_filter = (('status', ChoicesDropdownFilter),)
    search_fields = ('openai_batch_id', 'error_message')
    readonly_fields = (
        'openai_batch_id',
        'input_file_id',
        'output_file_id',
        'error_file_id',
        'status',
        'auto_apply',
        'taxonomy_fingerprint',
        'request_count',
        'completed_count',
        'failed_count',
        'prompt_tokens',
        'completion_tokens',
        'error_message',
        'created_at',
        'updated_at',
        'finished_at',
    )
    actions = ('refresh_selected_batches',)

    @admin.action(description='Проверить выбранные пакеты в OpenAI')
    def refresh_selected_batches(self, request, queryset):
        from catalog.classification import collect_catalog_part_type_batches

        ids = list(
            queryset.filter(status__in={'validating', 'in_progress', 'finalizing', 'cancelling'}).values_list(
                'pk', flat=True
            )
        )
        stats = collect_catalog_part_type_batches(ids)
        self.message_user(request, message=f'Проверено пакетов: {stats["checked"]}', level=messages.SUCCESS)

    def has_add_permission(self, request):
        return False


@admin.register(Brand)
class BrandAdmin(BaseModelAdmin, ImportExportMixin):
    list_display = ('id', 'name', 'slug', 'product_count', 'is_oem', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)

    list_filter = ('is_oem', 'is_active')

    search_fields = ('name', 'slug')
    prepopulated_fields = {'slug': ['name']}
    readonly_fields = ('id', 'created_at', 'updated_at')
    fieldsets = (('Бренд', {'fields': (('name', 'slug'), 'is_oem', 'description', 'image')}), SYSTEM_FIELDSET)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset.annotate(product_total=related_count(Product, 'brand_id'))

    @admin.display(description='Запчастей', ordering='product_total')
    def product_count(self, obj):
        return obj.product_total


class DepthListFilter(admin.SimpleListFilter):
    title = 'Уровень вложенности'
    parameter_name = 'depth'

    def lookups(self, request, model_admin):
        depths = model_admin.model.objects.order_by('depth').values_list('depth', flat=True).distinct()
        return [(d, f'Уровень {d}') for d in depths]

    def queryset(self, request, queryset):
        if self.value() is not None:
            return queryset.filter(depth=self.value())
        return queryset


class CategoryAttributeInline(SortableInlineMixin, TabularInline):
    tab = True
    model = CategoryAttribute
    fields = (
        'attribute',
        'attribute_data_type',
        'attribute_unit',
        'attribute_filterable',
        'is_required_in_category',
        'sort_order',
    )
    readonly_fields = ('attribute_data_type', 'attribute_unit', 'attribute_filterable')
    autocomplete_fields = ('attribute',)
    extra = 0
    show_change_link = True

    @staticmethod
    def _is_parent_category(obj):
        return bool(obj and obj.pk and obj.numchild > 0)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if self._is_parent_category(obj):
            readonly_fields.extend(('attribute', 'is_required_in_category', 'sort_order'))
        return tuple(dict.fromkeys(readonly_fields))

    def has_add_permission(self, request, obj=None):
        if self._is_parent_category(obj):
            return False
        return super().has_add_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if self._is_parent_category(obj):
            return False
        return super().has_delete_permission(request, obj)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('attribute', 'attribute__unit')

    @admin.display(description='Тип')
    def attribute_data_type(self, obj):
        return obj.attribute.get_data_type_display() if obj.attribute_id else None

    @admin.display(description='Ед. изм.')
    def attribute_unit(self, obj):
        return obj.attribute.unit if obj.attribute_id else None

    @admin.display(description='Фильтр', boolean=True)
    def attribute_filterable(self, obj):
        return obj.attribute.is_filterable if obj.attribute_id else None


class PartTypeInline(TabularInline):
    tab = True
    model = PartType
    extra = 0
    fields = ('name', 'slug', 'description', 'is_active')
    show_change_link = True


class CategoryMoveForm(MoveNodeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        position = self.fields['treebeard_position']
        position.choices = (
            ('first-child', 'Внутрь выбранной категории (в начало)'),
            ('left', 'Перед выбранной категорией (на том же уровне)'),
            ('right', 'После выбранной категории (на том же уровне)'),
        )
        position.widget = UnfoldAdminSelectWidget(choices=position.choices)
        position.help_text = 'Вид узла «Товарная категория» не задаёт уровень вложенности'
        reference = self.fields['treebeard_ref_node']
        reference.widget = UnfoldAdminSelect2Widget(choices=reference.choices)
        reference.help_text = (
            'Чтобы поставить категорию последней в корне (уровень 0), выберите последнюю корневую категорию '
            'и позицию «После выбранной категории». При редактировании без выбранной категории '
            'узел перемещается в начало корня. При отображении товарные категории всегда идут после разделов; '
            'ручной порядок сохраняется внутри каждого вида узлов'
        )


@admin.register(Category)
class CategoryAdmin(TreeAdmin, BaseModelAdmin, ImportExportMixin):
    form = movenodeform_factory(Category, form=CategoryMoveForm)
    change_list_template = 'admin/tree_change_list.html'

    list_display = (
        'name_display',
        'id',
        'node_type',
        'product_count',
        'attribute_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name_display',)

    list_filter = (DepthListFilter, 'node_type', 'is_active')

    search_fields = ('name', 'code', 'slug', 'path')

    prepopulated_fields = {'slug': ['name']}

    readonly_fields = ('id', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Категория',
            {'fields': (('name', 'slug'), ('code', 'node_type', 'sort_order'), 'description')},
        ),
        ('Медиа для фронтенда', {'fields': ('icon', 'image')}),
        ('Положение в дереве', {'classes': ('tab',), 'fields': (('treebeard_position', 'treebeard_ref_node'),)}),
        SYSTEM_TAB_FIELDSET,
    )

    list_per_page = 10_000  # Для вывода всех категорий на 1 странице
    inlines = (PartTypeInline, CategoryAttributeInline)

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(
            request,
            extra_context={**(extra_context or {}), 'has_change_permission': self.has_change_permission(request)},
        )

    def children_view(self, request, parent_id):
        if not self.has_view_permission(request):
            raise PermissionDenied

        request._treebeard_parent_id = parent_id
        cl = self.get_changelist_instance(request)
        cl.formset = None

        return JsonResponse(
            {
                'result_html': loader.get_template('admin/change_list_results.html').render(
                    unfold_result_list({'request': request}, cl),
                    request,
                ),
                'tree_context': tree_context(cl, request),
                'page': cl.page_num,
                'num_pages': cl.paginator.num_pages,
            }
        )

    def save_related(self, request, form, formsets, change):
        """После изменения инлайн-атрибутов синхронизируем родительские категории"""

        super().save_related(request, form, formsets, change)
        CategoryAttribute.sync_category_and_ancestors(form.instance)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.GET.get('field_name'):
            return queryset
        return queryset.annotate(
            attribute_total=related_count(CategoryAttribute, 'category_id'),
            product_total=related_count(Product, 'category_id'),
        )

    def get_search_results(self, request, queryset, search_term):
        """Переопределили для более удобной работы в autocomplete_fields"""

        queryset, use_distinct = super().get_search_results(request, queryset, search_term)

        queryset = queryset.order_by('path')
        if request.GET.get('field_name'):
            queryset = queryset.annotate(
                autocomplete_label=Concat(
                    Repeat(Value('-'), Greatest(F('depth') - 1, Value(0))),
                    Value(' '),
                    F('name'),
                ),
            )
        else:
            queryset = queryset.order_by(Case(When(node_type='product', then=Value(1)), default=Value(0)), 'path')
        return queryset, use_distinct

    @admin.display(description='Название')
    def name_display(self, obj):
        return obj.name

    @admin.display(description='Товаров', ordering='product_total')
    def product_count(self, obj):
        return getattr(obj, 'product_total', 0) if obj else 0

    @admin.display(description='Атрибутов', ordering='attribute_total')
    def attribute_count(self, obj):
        return getattr(obj, 'attribute_total', 0) if obj else 0

    def delete_queryset(self, request, queryset):
        """Перед удалением переносим все связи в «Разное»"""

        misc = Category.objects.get(id=1)
        for cat in queryset:
            if cat.pk == misc.pk:
                continue
            from catalog.remap import remap_category

            remap_category(cat, misc)

        super().delete_queryset(request, queryset)

    def delete_model(self, request, obj):
        """При удалении одной категории - тоже в «Разное»"""

        misc = Category.objects.get(id=1)
        if obj.pk != misc.pk:
            from catalog.remap import remap_category

            remap_category(obj, misc)

        super().delete_model(request, obj)


class PartTypeAdminForm(forms.ModelForm):
    jc_part_types = forms.ModelMultipleChoiceField(
        label='Типы запчастей JapanCar',
        queryset=JCPartType.objects.none(),
        required=False,
        widget=admin.widgets.FilteredSelectMultiple('Типы запчастей JapanCar', is_stacked=False),
    )

    class Meta:
        model = PartType
        fields = PartType.get_editable_fields()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        jc_part_types = JCPartType.objects.filter(Q(part_type__isnull=True) | Q(part_type_id=1))
        if self.instance.pk:
            jc_part_types = JCPartType.objects.filter(
                Q(part_type__isnull=True) | Q(part_type_id=1) | Q(part_type=self.instance)
            )
            self.fields['jc_part_types'].initial = JCPartType.objects.filter(part_type=self.instance)

        self.fields['jc_part_types'].queryset = jc_part_types.order_by('name')


@admin.register(PartType)
class PartTypeAdmin(BaseModelAdmin, ImportExportMixin):
    form = PartTypeAdminForm

    list_display = (
        'id',
        'category',
        'name',
        'grammatical_form',
        'product_count',
        'slug',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    list_editable = ('grammatical_form',)

    list_filter = (
        ('category', AutocompleteSelectMultipleFilter),
        'grammatical_form',
        ('grammatical_form', admin.EmptyFieldListFilter),
        'is_active',
    )

    list_select_related = ('category',)
    autocomplete_fields = list_select_related

    date_hierarchy = 'created_at'
    search_fields = ('name', 'aliases', 'slug', 'category__name', 'category__code', 'category__slug')

    prepopulated_fields = {'slug': ['name']}
    readonly_fields = ('id', 'created_at', 'updated_at')
    fieldsets = (
        (
            'Тип запчасти',
            {
                'fields': (
                    'category',
                    'name',
                    'aliases',
                    'assignment_rule',
                    'grammatical_form',
                    'slug',
                    'description',
                    'image',
                )
            },
        ),
        ('Интеграции', {'classes': ('tab',), 'fields': ('jc_part_types',)}),
        SYSTEM_TAB_FIELDSET,
    )

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related(*self.list_select_related)
        if request.GET.get('field_name'):
            return queryset
        return queryset.annotate(product_total=related_count(Product, 'part_type_id'))

    @admin.display(description='Товаров', ordering='product_total')
    def product_count(self, obj):
        return getattr(obj, 'product_total', 0) if obj else 0

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)

        if 'jc_part_types' not in form.cleaned_data:
            return

        part_type = form.instance
        selected_jc_part_type_ids = list(form.cleaned_data['jc_part_types'].values_list('id', flat=True))

        JCPartType.objects.filter(part_type=part_type).exclude(id__in=selected_jc_part_type_ids).update(part_type=None)
        JCPartType.objects.filter(id__in=selected_jc_part_type_ids).update(part_type_id=part_type.id)

    def delete_queryset(self, request, queryset):
        """Перед удалением переносим товары в «Разное»"""

        from catalog.remap import remap_part_type

        misc_cat = Category.objects.get(id=1)
        misc_pt = PartType.objects.get(category=misc_cat, pk=1)

        for pt in queryset:
            if pt.pk == misc_pt.pk:
                continue
            remap_part_type(pt, misc_pt)

        super().delete_queryset(request, queryset)

    def delete_model(self, request, obj):
        """При удалении одного типа - тоже в «Разное»"""

        from catalog.remap import remap_part_type

        misc_cat = Category.objects.get(id=1)
        misc_pt = PartType.objects.get(category=misc_cat, pk=1)
        if obj.pk != misc_pt.pk:
            remap_part_type(obj, misc_pt)

        super().delete_model(request, obj)


class ProductAttributeValueInline(BaseTabularInline):
    tab = True
    model = ProductAttributeValue
    fields = (
        'attribute',
        'attribute_data_type',
        'attribute_unit',
        'value_choice',
        'value_string',
        'value_integer',
        'value_float',
        'value_boolean',
        'value_date',
        'value_display',
    )
    readonly_fields = ('attribute_data_type', 'attribute_unit', 'value_display')
    autocomplete_fields = ('attribute', 'value_choice')
    autocomplete_depends_on = {
        'value_choice': 'attribute',
    }
    extra = 0
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('attribute', 'attribute__unit', 'value_choice')

    @admin.display(description='Тип')
    def attribute_data_type(self, obj):
        return obj.attribute.get_data_type_display() if obj.attribute_id else None

    @admin.display(description='Ед. изм.')
    def attribute_unit(self, obj):
        return obj.attribute.unit if obj.attribute_id else None

    @admin.display(description='Текущее значение')
    def value_display(self, obj):
        return obj.get_value() if obj.id else None


class PictureInline(SortableInlineMixin, TabularInline):
    tab = True
    model = Picture
    fields = ('image', 'source', 'sort_order', 'is_active')
    readonly_fields = ('image', 'source')
    extra = 0
    show_change_link = True


class ProductStockInline(TabularInline):
    tab = True
    model = ProductStock
    fields = ('warehouse', 'qty', 'reserved_qty', 'available_qty', 'price', 'old_price', 'wholesale_price', 'is_active')
    readonly_fields = ('available_qty', 'wholesale_price')
    autocomplete_fields = ('warehouse',)
    extra = 0
    show_change_link = True

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('warehouse')

    @admin.display(description='Доступно')
    def available_qty(self, obj):
        return max(obj.qty - obj.reserved_qty, 0) if obj.qty else None


class ProductPhotosFilter(DropdownFilter):
    title = 'Наличие фото'
    parameter_name = 'has_photos'

    def lookups(self, request, model_admin):
        return ('yes', 'Есть'), ('no', 'Нет')

    def queryset(self, request, queryset):
        pictures = Picture.objects.filter(product_id=OuterRef('pk'))
        if self.value() == 'yes':
            return queryset.filter(Exists(pictures))
        if self.value() == 'no':
            return queryset.filter(~Exists(pictures))
        return queryset


class ProductAdminForm(forms.ModelForm):
    def clean(self):
        cleaned_data = super().clean()
        if part_type := cleaned_data.get('part_type'):
            self.instance.category_id = part_type.category_id
        return cleaned_data


@admin.register(Product)
class ProductAdmin(BaseModelAdmin):
    form = ProductAdminForm
    change_form_after_template = 'admin/catalog/product/supplier_products.html'
    list_fullwidth = True
    list_display = (
        'id',
        'seller',
        'name',
        'min_price_display',
        'sku',
        'oem_codes_display',
        'brand',
        'category',
        'part_type',
        'classification_locked',
        'classification_source',
        'attribute_value_count',
        'vehicle_fitment_count',
        'analogue_count',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('name',)

    list_filter = (
        ('seller__owner', AutocompleteSelectMultipleFilter),
        ('seller', AutocompleteSelectMultipleFilter),
        ('brand', AutocompleteSelectMultipleFilter),
        ('category', AutocompleteSelectMultipleFilter),
        ('part_type', AutocompleteSelectMultipleFilter),
        'classification_locked',
        ('classification_source', ChoicesDropdownFilter),
        ('vehicle_fitments__generation__model__mark', AutocompleteSelectMultipleFilter),
        ('vehicle_fitments__generation__model', AutocompleteSelectMultipleFilter),
        ('vehicle_fitments__generation', AutocompleteSelectMultipleFilter),
        ProductPhotosFilter,
        'is_active',
    )
    list_select_related = ('seller', 'seller__owner', 'brand', 'category', 'part_type')
    autocomplete_fields = ('seller', 'brand', 'part_type')
    # Детерминированный порядок для пагинации (в т.ч. admin autocomplete),
    # иначе Django предупреждает об UnorderedObjectListWarning.
    ordering = ('-id',)

    date_hierarchy = 'created_at'
    search_fields = (
        '=id',
        'name',
        'sku',
        'sku_normalized',
        'oem',
        'oem_codes__element_icontains',
        'vehicle_fitments__generation__model__mark__name',
        'vehicle_fitments__generation__model__name',
        'vehicle_fitments__body__code',
        'vehicle_fitments__body__code_aliases__raw_code',
        'vehicle_fitments__engine__code',
    )

    prepopulated_fields = {'slug': ['name']}
    readonly_fields = (
        'id',
        'seller',
        'sku',
        'sku_normalized',
        'oem_codes_display',
        'category',
        'classification_source',
        'attribute_value_count',
        'vehicle_fitment_count',
        'analogue_count',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        ('Товар', {'fields': (('seller', 'oem_codes_display'), ('sku', 'sku_normalized'), 'name', 'slug')}),
        (
            'Классификация',
            {
                'classes': ('tab',),
                'fields': ('brand', 'category', 'part_type', 'classification_locked', 'classification_source'),
            },
        ),
        ('Описание', {'classes': ('tab',), 'fields': ('description',)}),
        ('Состояние', {'classes': ('tab',), 'fields': (('is_original', 'is_discounted', 'is_used'),)}),
        (
            'Сводка',
            {'classes': ('tab',), 'fields': (('attribute_value_count', 'vehicle_fitment_count'),)},
        ),
        SYSTEM_TAB_FIELDSET,
    )

    def render_change_form(self, request, context, add=False, change=False, form_url='', obj=None):
        context['supplier_products'] = (
            get_linked_supplier_products(request, self.admin_site, obj.pk) if obj is not None else []
        )
        return super().render_change_form(request, context, add, change, form_url, obj)

    def has_add_permission(self, request):
        return False  # Все могут только смотректь, но не добавлять товары руками

    def save_model(self, request, obj, form, change):
        if change and 'part_type' in form.changed_data:
            obj.classification_locked = True
            obj.classification_source = ProductClassificationSourceChoices.MANUAL
        elif change and 'classification_locked' in form.changed_data:
            obj.classification_source = (
                ProductClassificationSourceChoices.MANUAL
                if obj.classification_locked
                else ProductClassificationSourceChoices.SERVICE
            )
        super().save_model(request, obj, form, change)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                attribute_value_total=related_count(ProductAttributeValue, 'product_id'),
                vehicle_fitment_total=related_count(ProductVehicleFitment, 'product_id', is_active=True),
                analogue_total=related_count(ProductAnalogue, 'product_id'),
            )
        )

    @admin.display(description='Цена, от', ordering='min_price')
    def min_price_display(self, obj):
        return obj.min_price

    @admin.display(description='Коды OEM')
    def oem_codes_display(self, obj):
        return ', '.join(obj.effective_oem_codes) or None

    @admin.display(description='Характеристик', ordering='attribute_value_total')
    def attribute_value_count(self, obj):
        return getattr(obj, 'attribute_value_total', 0) if obj else 0

    @admin.display(description='Совместимостей', ordering='vehicle_fitment_total')
    def vehicle_fitment_count(self, obj):
        return getattr(obj, 'vehicle_fitment_total', 0) if obj else 0

    @admin.display(description='Связей', ordering='analogue_total')
    def analogue_count(self, obj):
        return getattr(obj, 'analogue_total', 0) if obj else 0


class ProductVehicleFitmentInline(BaseTabularInline):
    tab = True
    model = ProductVehicleFitment
    fields = ('generation', 'body', 'engine', 'modification', 'complectation', 'accuracy_level', 'comment', 'is_active')
    readonly_fields = ('accuracy_level',)
    autocomplete_fields = ('generation', 'body', 'engine', 'modification', 'complectation')
    autocomplete_depends_on = {
        'body': 'generation',
        'modification': ('generation', 'stage__generation'),
        'complectation': 'modification',
    }
    extra = 0
    show_change_link = True

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(
                'generation',
                'generation__model',
                'generation__model__mark',
                'body',
                'engine',
                'modification',
                'complectation',
            )
        )


class ProductAnalogueInline(BaseTabularInline):
    tab = True
    model = ProductAnalogue
    fk_name = 'product'
    fields = ('analogue', 'relation_type', 'source', 'created_at')
    readonly_fields = ('analogue', 'relation_type', 'source', 'created_at')
    extra = 0
    show_change_link = True

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('analogue', 'analogue__brand')


ProductAdmin.inlines = (
    ProductAttributeValueInline,
    ProductVehicleFitmentInline,
    ProductStockInline,
    PictureInline,
    ProductAnalogueInline,
)


@admin.register(Unit)
class UnitAdmin(BaseModelAdmin):
    list_display = ('id', 'name', 'symbol', 'attribute_count', 'is_active', 'created_at', 'updated_at')
    list_display_links = ('name',)
    list_filter = ('is_active',)
    search_fields = ('=id', 'name', 'symbol', 'description')
    readonly_fields = ('id', 'attribute_count', 'created_at', 'updated_at')
    fieldsets = (('Единица измерения', {'fields': (('name', 'symbol'), 'description')}), SYSTEM_FIELDSET)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(attribute_total=related_count(Attribute, 'unit_id'))

    @admin.display(description='Атрибутов', ordering='attribute_total')
    def attribute_count(self, obj):
        return getattr(obj, 'attribute_total', 0) if obj else 0


class AttributeChoiceInline(SortableInlineMixin, TabularInline):
    tab = True
    model = AttributeChoice
    fields = ('value', 'sort_order')
    extra = 0
    show_change_link = True


class AttributeCategoryInline(TabularInline):
    tab = True
    model = CategoryAttribute
    fields = ('category', 'is_required_in_category', 'sort_order')
    autocomplete_fields = ('category',)
    extra = 0
    show_change_link = True

    @staticmethod
    def _is_global_attribute(obj):
        return bool(obj and obj.pk and obj.is_global)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if self._is_global_attribute(obj):
            readonly_fields.extend(('category', 'is_required_in_category', 'sort_order'))
        return tuple(dict.fromkeys(readonly_fields))

    def has_add_permission(self, request, obj=None):
        if self._is_global_attribute(obj):
            return False
        return super().has_add_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if self._is_global_attribute(obj):
            return False
        return super().has_delete_permission(request, obj)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('category')


@admin.register(Attribute)
class AttributeAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'name',
        'data_type',
        'unit',
        'choice_count',
        'category_count',
        'product_value_count',
        'is_filterable',
        'is_required',
        'is_global',
        'sort_order',
        'is_active',
        'updated_at',
    )
    list_display_links = ('name',)
    list_filter = (
        ('unit', AutocompleteSelectMultipleFilter),
        'data_type',
        'is_filterable',
        'is_required',
        'is_global',
        'is_active',
    )
    list_select_related = ('unit',)
    autocomplete_fields = list_select_related
    search_fields = ('=id', 'name', 'unit__name')
    readonly_fields = (
        'id',
        'choice_count',
        'category_count',
        'product_value_count',
        'created_at',
        'updated_at',
    )
    fieldsets = (
        ('Атрибут', {'fields': (('name', 'unit', 'data_type'),)}),
        (
            'Использование',
            {'classes': ('tab',), 'fields': (('is_filterable', 'is_required'), ('sort_order', 'is_global'))},
        ),
        ('Сводка', {'classes': ('tab',), 'fields': (('choice_count', 'category_count', 'product_value_count'),)}),
        SYSTEM_TAB_FIELDSET,
    )
    inlines = (AttributeChoiceInline, AttributeCategoryInline)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related(*self.list_select_related)
            .annotate(
                choice_total=related_count(AttributeChoice, 'attribute_id'),
                category_total=related_count(CategoryAttribute, 'attribute_id'),
                product_value_total=related_count(ProductAttributeValue, 'attribute_id'),
            )
        )

    @admin.display(description='Вариантов', ordering='choice_total')
    def choice_count(self, obj):
        return getattr(obj, 'choice_total', 0) if obj else 0

    @admin.display(description='Категорий', ordering='category_total')
    def category_count(self, obj):
        return getattr(obj, 'category_total', 0) if obj else 0

    @admin.display(description='Значений', ordering='product_value_total')
    def product_value_count(self, obj):
        return getattr(obj, 'product_value_total', 0) if obj else 0


@admin.register(AttributeChoice)
class AttributeChoiceAdmin(BaseModelAdmin):
    list_display = ('id', 'attribute', 'attribute_data_type', 'value', 'sort_order')
    list_display_links = ('value',)
    list_filter = (('attribute', AutocompleteSelectMultipleFilter),)
    list_select_related = ('attribute', 'attribute__unit')
    autocomplete_fields = ('attribute',)
    search_fields = ('=id', 'value', 'attribute__name', 'attribute__unit__name')
    ordering = ('attribute__name', 'sort_order', 'value')
    fieldsets = (('Вариант значения', {'fields': ('attribute', 'value', 'sort_order')}),)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Тип', ordering='attribute__data_type')
    def attribute_data_type(self, obj):
        return obj.attribute.get_data_type_display()


@admin.register(Picture)
class PictureAdmin(BaseModelAdmin):
    list_display = ('id', 'product', 'source', 'image_preview', 'sort_order', 'is_active', 'updated_at')
    list_display_links = ('id',)
    list_filter = (
        ('product__seller', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        'source',
        'is_active',
    )
    list_select_related = ('product', 'product__brand', 'product__seller')
    autocomplete_fields = ('product',)
    search_fields = ('=id', 'product__name', 'product__sku', 'product__oem', 'product__oem_codes__element_icontains')
    ordering = ('product__name', 'sort_order', 'id')
    readonly_fields = ('id', 'image_preview', 'created_at', 'updated_at')
    fieldsets = (
        ('Изображение', {'fields': ('product', 'source', 'image', 'image_preview', 'sort_order')}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Превью')
    def image_preview(self, obj):
        return (
            format_html(
                '<img src="{}" style="height:48px;width:48px;object-fit:contain;" loading="lazy" />',
                obj.image.url,
            )
            if obj and obj.image
            else None
        )


@admin.register(CategoryAttribute)
class CategoryAttributeAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'category',
        'attribute',
        'attribute_data_type',
        'attribute_unit',
        'is_required_in_category',
        'sort_order',
    )
    list_display_links = ('id',)
    list_filter = (
        ('category', AutocompleteSelectMultipleFilter),
        ('attribute', AutocompleteSelectMultipleFilter),
        'is_required_in_category',
    )
    list_select_related = ('category', 'attribute', 'attribute__unit')
    autocomplete_fields = ('category', 'attribute')
    search_fields = ('=id', 'category__name', 'category__slug', 'attribute__name', 'attribute__unit__name')
    ordering = ('category__path', 'sort_order', 'attribute__name')
    readonly_fields = ('attribute_data_type', 'attribute_unit')
    fieldsets = (
        ('Категория и атрибут', {'fields': ('category', 'attribute')}),
        ('Настройки', {'fields': ('attribute_data_type', 'attribute_unit', 'is_required_in_category', 'sort_order')}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    def save_model(self, request, obj, form, change):
        """Синхронизация родительских категорий выполняется явно (сигналов больше нет)"""

        super().save_model(request, obj, form, change)
        if obj.category_id:
            CategoryAttribute.sync_category_and_ancestors(obj.category)

    def delete_model(self, request, obj):
        category = obj.category if obj.category_id else None
        super().delete_model(request, obj)
        if category is not None:
            CategoryAttribute.sync_category_and_ancestors(category)

    def delete_queryset(self, request, queryset):
        categories = list({obj.category for obj in queryset.select_related('category') if obj.category_id})
        super().delete_queryset(request, queryset)
        for category in categories:
            CategoryAttribute.sync_category_and_ancestors(category)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = list(super().get_readonly_fields(request, obj))
        if obj and obj.category_id and obj.category.numchild > 0:
            readonly_fields.extend(('category', 'attribute', 'is_required_in_category', 'sort_order'))
        return tuple(dict.fromkeys(readonly_fields))

    def has_delete_permission(self, request, obj=None):
        if obj and obj.category_id and obj.category.numchild > 0:
            return False
        return super().has_delete_permission(request, obj)

    @admin.display(description='Тип', ordering='attribute__data_type')
    def attribute_data_type(self, obj):
        return obj.attribute.get_data_type_display() if obj and obj.attribute_id else None

    @admin.display(description='Ед. изм.', ordering='attribute__unit__name')
    def attribute_unit(self, obj):
        return obj.attribute.unit if obj and obj.attribute_id else None


@admin.register(ProductAttributeValue)
class ProductAttributeValueAdmin(BaseModelAdmin):
    list_display = ('id', 'product', 'attribute', 'attribute_data_type', 'attribute_unit', 'value_display')
    list_display_links = ('id',)
    list_filter = (
        ('product__seller', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        ('attribute', AutocompleteSelectMultipleFilter),
        ('value_choice', AutocompleteSelectMultipleFilter),
    )
    list_select_related = (
        'product',
        'product__brand',
        'product__seller',
        'attribute',
        'attribute__unit',
        'value_choice',
    )
    autocomplete_fields = ('product', 'attribute', 'value_choice')
    autocomplete_depends_on = {
        'value_choice': 'attribute',
    }
    search_fields = (
        '=id',
        'product__name',
        'product__sku',
        'product__oem',
        'product__oem_codes__element_icontains',
        'attribute__name',
        'value_choice__value',
        'value_string',
    )
    readonly_fields = ('attribute_data_type', 'attribute_unit', 'value_display')
    fieldsets = (
        ('Связь', {'fields': ('product', 'attribute', 'attribute_data_type', 'attribute_unit')}),
        (
            'Значение',
            {
                'fields': (
                    'value_choice',
                    ('value_string', 'value_integer', 'value_float'),
                    ('value_boolean', 'value_date'),
                    'value_display',
                )
            },
        ),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Тип', ordering='attribute__data_type')
    def attribute_data_type(self, obj):
        return obj.attribute.get_data_type_display() if obj and obj.attribute_id else None

    @admin.display(description='Ед. изм.', ordering='attribute__unit__name')
    def attribute_unit(self, obj):
        return obj.attribute.unit if obj and obj.attribute_id else None

    @admin.display(description='Значение')
    def value_display(self, obj):
        return obj.get_value() if obj else None


class ProductVehicleFitmentSourceInline(ReadOnlyTabularInlineModelAdmin):
    model = ProductVehicleFitmentSource
    fields = ('source', 'source_id')


@admin.register(ProductVehicleFitment)
class ProductVehicleFitmentAdmin(BaseModelAdmin):
    inlines = (ProductVehicleFitmentSourceInline,)
    list_display = (
        'id',
        'product',
        'generation_display',
        'body_display',
        'engine',
        'modification',
        'complectation',
        'accuracy_level',
        'is_active',
        'updated_at',
    )
    list_display_links = ('id',)
    list_filter = (
        ('product__seller', AutocompleteSelectMultipleFilter),
        ('generation__model__mark', AutocompleteSelectMultipleFilter),
        ('generation__model', AutocompleteSelectMultipleFilter),
        ('generation', AutocompleteSelectMultipleFilter),
        ('body', AutocompleteSelectMultipleFilter),
        ('engine', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    list_select_related = (
        'product',
        'product__brand',
        'product__seller',
        'generation',
        'generation__model',
        'generation__model__mark',
        'body',
        'body__body_type',
        'engine',
        'modification',
        'complectation',
    )
    autocomplete_fields = ('product', 'generation', 'body', 'engine', 'modification', 'complectation')
    autocomplete_depends_on = {
        'body': 'generation',
        'modification': ('generation', 'stage__generation'),
        'complectation': 'modification',
    }
    search_fields = (
        '=id',
        'product__name',
        'product__sku',
        'product__oem',
        'product__oem_codes__element_icontains',
        'generation__model__mark__name',
        'generation__model__name',
        'body__code',
        'body__code_aliases__raw_code',
        'engine__code',
        'comment',
    )
    readonly_fields = ('id', 'accuracy_level_display', 'created_at', 'updated_at')
    fieldsets = (
        ('Товар', {'fields': ('product',)}),
        ('Автомобиль', {'fields': ('generation', ('body', 'engine'), ('modification', 'complectation'))}),
        ('Комментарий', {'fields': ('comment',)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Авто', ordering='generation__model__name')
    def generation_display(self, obj):
        model = obj.generation.model
        return f'{model.mark.name} {model.name} {obj.generation.name}'

    @admin.display(description='Кузов', ordering='body__code')
    def body_display(self, obj):
        if not obj.body_id:
            return None
        return obj.body.public_code or obj.body.body_type.full_name

    @admin.display(description='Точность')
    def accuracy_level_display(self, obj):
        return obj.accuracy_level if obj else None


@admin.register(ProductStock)
class ProductStockAdmin(BaseModelAdmin):
    list_display = (
        'id',
        'product',
        'warehouse',
        'qty',
        'reserved_qty',
        'available_qty',
        'price',
        'wholesale_price',
        'is_active',
        'created_at',
        'updated_at',
    )
    list_display_links = ('id',)

    list_filter = (
        ('product__seller', AutocompleteSelectMultipleFilter),
        ('product', AutocompleteSelectMultipleFilter),
        ('warehouse', AutocompleteSelectMultipleFilter),
        'is_active',
    )
    # Колонка warehouse рендерит Warehouse.__str__ → SellerBranch.__str__,
    # который обращается к seller и city. Тянем всю цепочку, иначе N+1
    # (≈3 запроса на строку) превращается в сотни запросов на страницу.
    list_select_related = (
        'product',
        'product__brand',
        'product__seller',
        'warehouse',
        'warehouse__seller_branch',
        'warehouse__seller_branch__seller',
        'warehouse__seller_branch__city',
    )
    autocomplete_fields = ('product', 'warehouse')

    search_fields = ('id', 'product__name', 'product__sku', 'warehouse__name')
    readonly_fields = ('id', 'available_qty', 'created_at', 'updated_at')
    fieldsets = (
        ('Остаток', {'fields': ('product', 'warehouse', ('qty', 'reserved_qty', 'available_qty'))}),
        ('Цена', {'fields': (('price', 'wholesale_price'),)}),
        SYSTEM_FIELDSET,
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related(*self.list_select_related)

    @admin.display(description='Доступно')
    def available_qty(self, obj):
        if not obj or obj.qty is None:
            return '-'
        return max(obj.qty - obj.reserved_qty, 0)
