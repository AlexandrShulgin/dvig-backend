from importlib import import_module

from django.apps import apps


class Registry[T]:
    """Универсальный реестр классов с авто обнаружением модулей Django-приложений"""

    def __init__(
        self,
        *,
        base_cls: type[T],
        config_error: type[Exception],
        module_suffix: str,
        slug_label: str,
    ):
        self._base_cls = base_cls
        self._config_error = config_error
        self._module_suffix = module_suffix
        self._slug_label = slug_label
        self._registry: dict[str, type[T]] = {}
        self._is_discovered = False

    def register(self, cls: type[T] | None = None, *, slug: str | None = None):
        """Регистрирует класс в реестре, используется как декоратор"""

        def decorator(target: type[T]) -> type[T]:
            if not issubclass(target, self._base_cls):
                raise self._config_error(f'{target.__name__} должен наследоваться от {self._base_cls.__name__}')

            target_slug = slug or target.__name__
            registered_cls = self._registry.get(target_slug)
            if registered_cls and registered_cls is not target:
                raise self._config_error(f'{self._slug_label} slug "{target_slug}" уже зарегистрирован')

            self._registry[target_slug] = target
            return target

        if cls is None:
            return decorator

        return decorator(cls)

    def autodiscover(self):
        """Импортирует модули с регистрациями из установленных Django-приложений"""

        if self._is_discovered:
            return

        for app_config in apps.get_app_configs():
            module_name = f'{app_config.name}.{self._module_suffix}'
            try:
                import_module(module_name)
            except ModuleNotFoundError as error:
                if error.name == module_name:
                    continue
                raise

        self._is_discovered = True

    def get_all(self) -> dict[str, type[T]]:
        self.autodiscover()
        return dict(sorted(self._registry.items(), key=lambda item: item[1].__doc__ or item[0]))

    def get(self, slug: str) -> type[T]:
        cls = self.get_all().get(slug)
        if not cls:
            raise KeyError(slug)

        return cls
