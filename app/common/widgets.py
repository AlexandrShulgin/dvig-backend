from django.conf import settings
from django.utils.html import format_html
from django.forms.utils import flatatt
from django.utils.safestring import mark_safe
from django.contrib.gis.forms.widgets import BaseGeometryWidget

from unfold.widgets import UnfoldAdminTextInputWidget


class YandexPointWidget(BaseGeometryWidget):
    """Виджет точки GeoDjango на Яндекс Картах"""

    geom_type = 'POINT'
    map_srid = settings.SRID

    def get_context(self, name: str, value, attrs: dict | None) -> dict:
        context = super().get_context(name, value, attrs)
        context['yandex_maps_api_key'] = settings.YANDEX_MAPS_API_KEY
        return context

    def render(self, name, value, attrs=None, renderer=None):
        _ = renderer
        context = self.get_context(name, value, attrs)
        input_attrs = context['widget']['attrs']
        input_attrs['class'] = 'yandex-point-widget__input'
        readonly = bool(input_attrs.get('readonly') or input_attrs.get('disabled'))
        hint = ''
        if not readonly:
            hint = mark_safe(
                '<div class="yandex-point-widget__hint">'
                'Кликните по карте или перетащите метку, чтобы изменить координаты.'
                '</div>'
            )
        return format_html(
            '<div class="yandex-point-widget" data-yandex-point-widget data-api-key="{}" '
            'data-default-lat="56.8389" data-default-lon="60.6057" data-readonly="{}">'
            '<input type="text" name="{}" value="{}"{}>'
            '<div class="yandex-point-widget__map" aria-label="Карта"></div>'
            '{}</div>',
            context['yandex_maps_api_key'],
            str(readonly).lower(),
            name,
            context['serialized'],
            mark_safe(flatatt(input_attrs)),
            hint,
        )

    class Media:
        js = ('common/js/yandex_point_widget.js',)
        css = {'all': ('common/css/yandex_point_widget.css',)}


class AddressWidget(UnfoldAdminTextInputWidget):
    """
    Текстовый виджет с автоподсказками DaData для ввода адреса.

    При вводе вызывает прокси-эндпоинт /api/dadata/suggest/address
    и показывает выпадающий список подсказок с автозаполнением.
    Стилизован под Unfold (наследует UnfoldAdminTextInputWidget).

    Параметры:
        fill_fields: словарь {ключ_dadata: html_id_поля} для заполнения
                     связанных полей (ФИАС, индекс, город и т.д.)
        geo_field:   имя PointField на форме - при выборе подсказки
                     координаты автоматически запишутся в SRID-формате
                     и обновят карту Django GIS виджета.

    Пример с geo_field:
        address = AddressField(geo_field='location')
    """

    def __init__(
        self,
        attrs: dict | None = None,
        geo_field: str | None = None,
        fill_fields: dict[str, str] | None = None,
    ):
        if attrs is None:
            attrs = {}
        attrs.setdefault('data-dadata', 'address')
        attrs.setdefault('autocomplete', 'off')
        super().__init__(attrs=attrs)
        self.geo_field = geo_field
        self.fill_fields = fill_fields or {}

    def get_context(self, name: str, value, attrs: dict | None) -> dict:
        context: dict = super().get_context(name, value, attrs)
        for key, target_id in self.fill_fields.items():
            context['widget']['attrs'][f'data-dadata-fill-{key}'] = target_id
        if self.geo_field:
            context['widget']['attrs']['data-dadata-geo-field'] = f'id_{self.geo_field}'
        return context

    class Media:
        js = ('common/js/address_widget.js',)
        css = {'all': ('common/css/address_widget.css',)}


class LocalityWidget(UnfoldAdminTextInputWidget):
    """Текстовый виджет DaData для выбора города или населённого пункта"""

    def __init__(
        self,
        attrs: dict | None = None,
        fias_field_id: str | None = None,
    ):
        if attrs is None:
            attrs = {}
        attrs.setdefault('data-dadata', 'locality')
        attrs.setdefault('autocomplete', 'off')
        super().__init__(attrs=attrs)
        self.fias_field_id = fias_field_id

    def get_context(self, name: str, value, attrs: dict | None) -> dict:
        context: dict = super().get_context(name, value, attrs)
        if self.fias_field_id:
            context['widget']['attrs']['data-dadata-fias-field'] = self.fias_field_id
        return context

    class Media:
        js = ('common/js/locality_widget.js',)
        css = {'all': ('common/css/address_widget.css',)}
