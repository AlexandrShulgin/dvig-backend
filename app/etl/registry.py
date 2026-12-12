from utils.registry import Registry

from .wrapper import ETLWrapper, ETLConfigError


_etl_registry: Registry[ETLWrapper] = Registry(
    base_cls=ETLWrapper,
    config_error=ETLConfigError,
    module_suffix='etl',
    slug_label='ETL',
)


def register_etl(etl_cls: type[ETLWrapper] | None = None, *, slug: str | None = None):
    """Регистрирует ETL-класс для запуска из админки"""

    return _etl_registry.register(etl_cls, slug=slug)


def autodiscover_etl_modules():
    """Импортирует etl.py из установленных Django-приложений"""

    _etl_registry.autodiscover()


def get_registered_etls() -> dict[str, type[ETLWrapper]]:
    return _etl_registry.get_all()


def get_registered_etl(slug: str) -> type[ETLWrapper]:
    return _etl_registry.get(slug)
