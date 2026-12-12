from django import forms
from django.forms import formset_factory
from django.utils import timezone

from unfold.widgets import UnfoldAdminSplitDateTimeWidget


class CarrierDeliveryCompletionForm(forms.Form):
    """Дата фактического получения заказа у перевозчика"""

    completed_at = forms.SplitDateTimeField(
        label='Дата и время получения',
        initial=timezone.localtime,
        widget=UnfoldAdminSplitDateTimeWidget,
    )

    def clean_completed_at(self):
        completed_at = self.cleaned_data['completed_at']
        if completed_at > timezone.now():
            raise forms.ValidationError('Дата получения не может быть в будущем')
        return completed_at


class CargoPlaceForm(forms.Form):
    """Параметры одного грузового места заказа"""

    length_cm = forms.IntegerField(label='Длина, см', min_value=1, max_value=1000)
    width_cm = forms.IntegerField(label='Ширина, см', min_value=1, max_value=1000)
    height_cm = forms.IntegerField(label='Высота, см', min_value=1, max_value=1000)
    weight_kg = forms.DecimalField(label='Вес, кг', min_value=0.001, max_value=10_000, max_digits=8, decimal_places=3)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        input_classes = (
            'border border-base-200 bg-white rounded-default shadow-xs text-sm w-full px-3 py-2 '
            'dark:bg-base-900 dark:border-base-700 dark:text-font-default-dark'
        )
        for field in self.fields.values():
            field.widget.attrs['class'] = input_classes


CargoPlaceFormSet = formset_factory(
    CargoPlaceForm,
    extra=0,
    min_num=1,
    max_num=20,
    validate_min=True,
    validate_max=True,
    can_delete=True,
)
