from django import forms

from .wrapper import ReportWrapper, ReportConfigError


RESERVED_FIELD_NAMES = ('requested_by', 'report_id', 'celery_task_id')


def build_report_run_form(report_cls: type[ReportWrapper], *, requested_by=None) -> type:
    parameter_fields = report_cls.get_parameter_fields()
    if requested_by and not requested_by.is_superuser:
        if seller_field := parameter_fields.get('seller'):
            from seller.permissions import get_user_sellers

            allowed = {str(pk) for pk in get_user_sellers(requested_by).values_list('pk', flat=True)}
            seller_field.choices = [
                choice for choice in seller_field.choices if choice[0] == 'all' or choice[0] in allowed
            ]
        if pickup_field := parameter_fields.get('pickup_point'):
            from pickup.models import PickupPoint

            allowed = {str(pk) for pk in PickupPoint.objects.filter(owner=requested_by).values_list('pk', flat=True)}
            pickup_field.choices = [
                choice for choice in pickup_field.choices if choice[0] == 'all' or choice[0] in allowed
            ]
    conflicting_fields = set(RESERVED_FIELD_NAMES).intersection(parameter_fields)
    if conflicting_fields:
        raise ReportConfigError(f'Зарезервированные имена параметров отчета: {sorted(conflicting_fields)}')

    def clean(form):
        cleaned_data = forms.Form.clean(form)
        try:
            report_cls.validate_period(cleaned_data)
        except ValueError as error:
            raise forms.ValidationError(str(error)) from error
        return cleaned_data

    fields: dict[str, object] = {
        **parameter_fields,
        'clean': clean,
        '__module__': __name__,
    }

    return type(f'{report_cls.__name__}RunForm', (forms.Form,), fields)
