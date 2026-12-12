from django.core.checks import Error, register

from .registry import get_registered_etls


@register()
def check_etl_flow_docstrings(app_configs, **kwargs):
    errors: list = []
    for slug, etl_cls in get_registered_etls().items():
        for func in etl_cls._get_flow_functions():
            if not func.__doc__:
                errors.append(  # noqa: PERF401
                    Error(
                        f'Нет __doc__ для #{func._flow_step} {func.__name__} в ETL {slug}',
                        obj=etl_cls,
                        id='etl.E001',
                    )
                )
    return errors
