from importlib import import_module

from django.apps import apps, AppConfig

from transport_companies.base import BaseTransportCompany


def get_transport_company_code(app_config: AppConfig) -> str:
    """Возвращает код ТК из label Django-приложения"""

    return getattr(app_config, 'transport_company_code', app_config.label)


def get_transport_company_choices() -> list[tuple[str, str]]:
    """Собирает коды и названия из зарегистрированных transport_companies.* приложений"""

    seen: set[str] = set()
    choices: list[tuple[str, str]] = []

    for app_config in apps.get_app_configs():
        if not app_config.name.startswith('transport_companies.'):
            continue
        if app_config.label == 'transport_common':
            continue
        code = get_transport_company_code(app_config)
        if not code or code in seen:
            continue
        seen.add(code)
        choices.append((code, str(app_config.verbose_name)))

    return choices


def get_transport_company_instance(code: str):
    """Возвращает экземпляр транспортной компании по коду"""

    for app_config in apps.get_app_configs():
        if not app_config.name.startswith('transport_companies.'):
            continue
        app_code = get_transport_company_code(app_config)
        if app_code != code:
            continue

        instance = getattr(app_config, 'company', None)
        if instance is not None:
            instance.app_config = app_config
            return instance

        # Ленивая загрузка: импорт класса из models модуля приложения
        module = import_module(f'{app_config.name}.models')
        for attr_name in dir(module):
            attr = getattr(module, attr_name)
            try:
                if issubclass(attr, BaseTransportCompany) and attr is not BaseTransportCompany:
                    instance = attr(app_config=app_config)
                    app_config.company = instance
                    return instance
            except TypeError:
                continue

    raise ValueError(f'Транспортная компания с кодом {code!r} не найдена')
