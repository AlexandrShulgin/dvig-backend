from django import forms
from django.db.models import Q, Count, Exists, OuterRef
from django.views.generic import TemplateView

from catalog.models import Picture, Product, ProductStock
from suppliers.choices import get_supplier_choices
from suppliers.rossko.models import RSProduct
from suppliers.shatem.models import SMProduct
from suppliers.japancar.models import JCProduct
from suppliers.autotrade.models import ATPart
from suppliers.forum_auto.models import FAPicture, FAProduct

from unfold.views import UnfoldModelAdminViewMixin
from unfold.widgets import UnfoldAdminSelectWidget


SUPPLIER_PRODUCTS = {
    'rossko': RSProduct,
    'shatem': SMProduct,
    'autotrade': ATPart,
    'forum_auto': FAProduct,
    'japancar': JCProduct,
}


class SupplierStatisticsFilterForm(forms.Form):
    supplier = forms.ChoiceField(label='Поставщик', required=False, widget=UnfoldAdminSelectWidget)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['supplier'].choices = [('', 'Все поставщики'), *get_supplier_choices()]


def with_catalog_photo(queryset, product_field):
    """Проверяет наличие активного фото с непустым файлом без размножения строк"""
    pictures = Picture.objects.filter(product_id=OuterRef(product_field), is_active=True).exclude(image='')
    return queryset.annotate(has_photo=Exists(pictures))


def stock_counts():
    return {
        'products': Count('product_id', distinct=True),
        'without_photo': Count('product_id', distinct=True, filter=Q(has_photo=False)),
        'warehouses': Count('warehouse_id', distinct=True),
    }


def supplier_source_counts(code, model):
    """Считает загруженные карточки и сведения о фото отдельно от опубликованного каталога"""
    products = model.objects.all()
    if code == 'forum_auto':
        pictures = FAPicture.objects.filter(product_id=OuterRef('pk'), is_active=True).exclude(image='')
        products = products.annotate(source_photo=Exists(pictures))
        without_photo = Q(source_photo=False)
    elif code == 'japancar':
        without_photo = Q(photos_count=0) | Q(photos_count__isnull=True)
    else:
        without_photo = Q(image_urls=[])
    return with_catalog_photo(products, 'product_id').aggregate(
        total=Count('pk'),
        active=Count('pk', filter=Q(is_active=True)),
        linked=Count('pk', filter=Q(product__isnull=False)),
        published=Count('product_id', distinct=True),
        published_without_photo=Count('product_id', distinct=True, filter=Q(has_photo=False)),
        source_without_photo=Count('pk', filter=without_photo),
    )


class SupplierStatisticsView(UnfoldModelAdminViewMixin, TemplateView):
    title = 'Статистика каталога поставщиков'
    permission_required = ()
    template_name = 'admin/suppliers/statistics.html'

    def has_permission(self):
        return self.request.user.is_superuser

    def get_context_data(self, **kwargs):
        """Собирает сводку карточек, фотографий и доступных позиций без повторов по складам"""
        context = super().get_context_data(**kwargs)
        form = SupplierStatisticsFilterForm(self.request.GET)
        selected = form.cleaned_data['supplier'] if form.is_valid() else ''
        choices = [(code, name) for code, name in get_supplier_choices() if not selected or code == selected]
        codes = [code for code, _ in choices]

        catalog = with_catalog_photo(Product.objects.all(), 'pk').aggregate(
            total=Count('pk'),
            active=Count('pk', filter=Q(is_active=True)),
            without_photo=Count('pk', filter=Q(has_photo=False)),
            active_without_photo=Count('pk', filter=Q(is_active=True, has_photo=False)),
        )
        stocks = with_catalog_photo(
            ProductStock.objects.available().filter(product__is_active=True, warehouse__supplier_code__in=codes),
            'product_id',
        )
        available = stocks.aggregate(**stock_counts())
        supplier_counts = {
            row['warehouse__supplier_code']: row
            for row in stocks.values('warehouse__supplier_code').annotate(**stock_counts()).order_by()
        }
        suppliers = []
        for code, name in choices:
            suppliers.append(
                {
                    'name': name,
                    **supplier_source_counts(code, SUPPLIER_PRODUCTS[code]),
                    **supplier_counts.get(code, {'products': 0, 'without_photo': 0, 'warehouses': 0}),
                }
            )

        cards = [
            {'title': 'Карточек во всём каталоге', 'value': catalog['total']},
            {'title': 'Активных карточек', 'value': catalog['active']},
            {'title': 'Без единого фото', 'value': catalog['without_photo']},
            {'title': 'Активных без фото', 'value': catalog['active_without_photo']},
            {'title': 'В наличии у выбранных поставщиков', 'value': available['products']},
            {'title': 'В наличии без фото', 'value': available['without_photo']},
        ]
        city_field = 'warehouse__seller_branch__city__name'
        city_id_field = 'warehouse__seller_branch__city_id'
        region_field = 'warehouse__seller_branch__city__region__name'
        cities = list(
            stocks.values(city_id_field, city_field, region_field).annotate(**stock_counts()).order_by(city_field)
        )
        names = dict(choices)
        city_suppliers = list(
            stocks.values(city_id_field, city_field, region_field, 'warehouse__supplier_code')
            .annotate(**stock_counts())
            .order_by(city_field, 'warehouse__supplier_code')
        )
        for row in [*cities, *city_suppliers]:
            row['city'] = row[city_field] or 'Город не указан'
            row['region'] = row[region_field] or ''
            row['supplier'] = names.get(row.get('warehouse__supplier_code'), '')
            row['photo_percent'] = round((row['products'] - row['without_photo']) * 100 / row['products'], 1)
        context.update(filter_form=form, cards=cards, suppliers=suppliers, cities=cities, city_suppliers=city_suppliers)
        return context
