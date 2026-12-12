from django import forms
from django.core.exceptions import ValidationError

from geo.models import City
from common.widgets import LocalityWidget
from geo.services.dadata import DadataLocalityError, fetch_dadata_locality


class CityAdminForm(forms.ModelForm):
    """Форма создания города или села из DaData"""

    dadata_query = forms.CharField(
        label='Город или населённый пункт',
        help_text='Начните вводить название и выберите подсказку DaData',
        widget=LocalityWidget(fias_field_id='id_dadata_fias_id'),
    )
    dadata_fias_id = forms.CharField(widget=forms.HiddenInput)
    map_zoom = forms.IntegerField(
        label='Обзорный масштаб карты',
        help_text='Максимальный масштаб карты (от 1 до 18)',
        min_value=1,
        max_value=18,
        initial=10,
        required=False,
    )

    class Meta:
        model = City
        fields = (
            'dadata_query',
            'dadata_fias_id',
            'timezone',
            'ordering',
            'map_zoom',
            'is_active',
        )

    def clean_dadata_fias_id(self):
        fias_id = self.cleaned_data['dadata_fias_id']
        try:
            self.dadata_data = fetch_dadata_locality(fias_id)
        except DadataLocalityError as error:
            raise ValidationError(str(error)) from error
        except Exception as error:
            raise ValidationError('Не удалось проверить населённый пункт в DaData') from error

        return fias_id

    def save(self, commit=True):
        city, _ = City.get_or_create_from_dadata(self.dadata_data)

        update_fields = []
        timezone = self.cleaned_data.get('timezone') or city.region.timezone
        if timezone is not None and city.timezone != timezone:
            city.timezone = timezone
            update_fields.append('timezone')

        ordering = self.cleaned_data.get('ordering')
        if ordering is not None and city.ordering != ordering:
            city.ordering = ordering
            update_fields.append('ordering')

        map_zoom = self.cleaned_data.get('map_zoom')
        if map_zoom is not None and city.map_zoom != map_zoom:
            city.map_zoom = map_zoom
            update_fields.append('map_zoom')

        is_active = self.cleaned_data.get('is_active')
        if is_active is not None and city.is_active != is_active:
            city.is_active = is_active
            update_fields.append('is_active')

        if update_fields and commit:
            update_fields.append('updated_at')
            city.save(update_fields=update_fields)

        self.instance = city
        return city

    def save_m2m(self):
        return None
