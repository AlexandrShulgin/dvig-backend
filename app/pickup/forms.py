from django import forms

from pickup.models import PickupPoint
from pickup.permissions import get_user_pickup_points, get_current_pickup_point

from unfold.widgets import UnfoldAdminSelect2Widget


class CurrentPickupPointForm(forms.Form):
    pickup_point = forms.ModelChoiceField(
        label='Текущий ПВЗ',
        queryset=PickupPoint.objects.none(),
        empty_label=None,
        widget=UnfoldAdminSelect2Widget(
            attrs={
                'aria-label': 'Текущий ПВЗ',
                'data-width': 'style',
                'onchange': 'this.form.submit()',
                'style': 'width: clamp(10rem, 24vw, 20rem);',
            }
        ),
    )

    def __init__(self, request, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['pickup_point'].queryset = get_user_pickup_points(request.user).order_by('city__name', 'name', 'pk')
        if not self.is_bound and (pickup_point := get_current_pickup_point(request)):
            self.initial['pickup_point'] = pickup_point.pk
