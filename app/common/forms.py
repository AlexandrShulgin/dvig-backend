from django import forms

from unfold.widgets import (
    UnfoldAdminDateWidget,
    UnfoldAdminTimeWidget,
    UnfoldAdminSelectWidget,
    UnfoldAdminSelect2Widget,
    UnfoldAdminURLInputWidget,
    UnfoldBooleanSwitchWidget,
    UnfoldAdminFileFieldWidget,
    UnfoldAdminTextInputWidget,
    UnfoldAdminEmailInputWidget,
    UnfoldAdminDecimalFieldWidget,
    UnfoldAdminIntegerFieldWidget,
    UnfoldAdminSplitDateTimeWidget,
    UnfoldAdminSelect2MultipleWidget,
)


def get_unfold_widget(field_class: type[forms.Field]) -> forms.Widget:
    """Возвращает стандартный Unfold-виджет для поля формы"""

    widgets = (
        (forms.DateTimeField, UnfoldAdminSplitDateTimeWidget),
        (forms.DateField, UnfoldAdminDateWidget),
        (forms.TimeField, UnfoldAdminTimeWidget),
        (forms.BooleanField, UnfoldBooleanSwitchWidget),
        (forms.IntegerField, UnfoldAdminIntegerFieldWidget),
        (forms.DecimalField, UnfoldAdminDecimalFieldWidget),
        (forms.EmailField, UnfoldAdminEmailInputWidget),
        (forms.URLField, UnfoldAdminURLInputWidget),
        (forms.FileField, UnfoldAdminFileFieldWidget),
        (forms.ModelMultipleChoiceField, UnfoldAdminSelect2MultipleWidget),
        (forms.ModelChoiceField, UnfoldAdminSelect2Widget),
        (forms.ChoiceField, UnfoldAdminSelectWidget),
        (forms.CharField, UnfoldAdminTextInputWidget),
    )
    return next((widget for field, widget in widgets if issubclass(field_class, field)), UnfoldAdminTextInputWidget)()
