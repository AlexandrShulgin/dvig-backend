from django import forms

from .wrapper import ETLWrapper, ETLConfigError, ETL_DEFAULT_LOG_LEVEL, ETL_LOG_LEVEL_CHOICES

from unfold.widgets import UnfoldAdminSelectWidget, UnfoldBooleanSwitchWidget


WRAPPER_FIELD_NAMES = ('etl_logging_extra', 'etl_log_level')


def build_etl_run_form(etl_cls: type[ETLWrapper]) -> type:
    parameter_fields = etl_cls.get_parameter_fields()
    conflicting_fields = set(WRAPPER_FIELD_NAMES).intersection(parameter_fields)
    if conflicting_fields:
        raise ETLConfigError(f'Зарезервированные имена параметров ETL: {sorted(conflicting_fields)}')

    fields: dict[str, object] = {
        **parameter_fields,
        'etl_logging_extra': forms.BooleanField(
            label='Сохранять расширенные данные в лог',
            required=False,
            help_text='Может заметно увеличить размер логов ETLStep.',
            widget=UnfoldBooleanSwitchWidget(),
        ),
        'etl_log_level': forms.ChoiceField(
            label='Уровень логирования',
            choices=ETL_LOG_LEVEL_CHOICES,
            initial=ETL_DEFAULT_LOG_LEVEL,
            required=False,
            help_text='В лог ETLStep попадут записи выбранного уровня и выше.',
            widget=UnfoldAdminSelectWidget(),
        ),
        '__module__': __name__,
    }

    return type(f'{etl_cls.__name__}RunForm', (forms.Form,), fields)
