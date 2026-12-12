from django.apps import apps


def get_supplier_code(app_config) -> str:
    """Возвращает код поставщика из имени Django-приложения"""

    return app_config.name.split('.')[-1]


def get_supplier_choices() -> list[tuple[str, str]]:
    """Собирает коды и названия из зарегистрированных suppliers.* приложений"""

    seen: set[str] = set()
    choices: list[tuple[str, str]] = []

    for app_config in apps.get_app_configs():
        if not app_config.name.startswith('suppliers.') or app_config.name.startswith('suppliers.common'):
            continue
        code: str = get_supplier_code(app_config)
        if not code or code in seen:
            continue
        seen.add(code)
        choices.append((code, str(app_config.verbose_name)))

    return choices


def get_supplier_instance(code: str):
    """Возвращает экземпляр поставщика по коду"""

    # TODO: Доделать
