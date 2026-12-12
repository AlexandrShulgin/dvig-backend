"""Базовый класс и registry провайдеров поставщиков.

Зеркально `transport_companies/base.py`: каждый поставщик - Django-приложение
`suppliers.<code>`, провайдер - класс в модуле `suppliers.<code>.provider`.

Методы по умолчанию кидают `NotImplementedError`: для такого поставщика поток
`SupplierOrder` работает в ручном режиме (менеджер оформляет заказ на сайте
поставщика и вносит внешний номер в админке).
"""

from importlib import import_module
from dataclasses import field, dataclass

from django.apps import apps, AppConfig


class SupplierProviderError(Exception):
    """Ошибка взаимодействия с API поставщика"""


class SupplierProviderNotConfiguredError(SupplierProviderError):
    """Провайдер поставщика не настроен (нет учётных данных)"""


@dataclass(frozen=True)
class SupplierOrderPlacement:
    """Результат оформления заказа у поставщика"""

    external_id: str
    raw_response: dict = field(default_factory=dict)


class BaseSupplierProvider:
    """Базовый класс провайдера поставщика"""

    def __init__(self, *, app_config: AppConfig | None = None):
        self.app_config = app_config or apps.get_containing_app_config(self.__class__.__module__)

    @property
    def code(self) -> str:
        return self.app_config.name.split('.')[-1] if self.app_config else ''

    @property
    def name(self) -> str:
        return str(self.app_config.verbose_name) if self.app_config else self.__class__.__name__

    @property
    def is_configured(self) -> bool:
        """Заданы ли учётные данные для работы с API"""

        return True

    def get_stock(self, *, article: str, brand: str) -> list[dict]:
        """Актуальные остатки и цены по артикулу и бренду"""

        raise NotImplementedError(f'{self.name}: получение остатков не реализовано')

    def get_delivery_options(self, *, items: list, destination) -> list[dict]:
        """Доступные варианты доставки для набора позиций"""

        raise NotImplementedError(f'{self.name}: получение вариантов доставки не реализовано')

    def create_order(self, supplier_order) -> SupplierOrderPlacement:
        """Оформляет заказ у поставщика и возвращает внешний номер"""

        raise NotImplementedError(f'{self.name}: оформление заказа через API не реализовано')

    def get_order_status(self, external_id: str) -> dict:
        """Статус заказа у поставщика по внешнему номеру"""

        raise NotImplementedError(f'{self.name}: получение статуса заказа не реализовано')

    def cancel_order(self, external_id: str) -> bool:
        """Отмена заказа у поставщика"""

        raise NotImplementedError(f'{self.name}: отмена заказа не реализована')


def get_supplier_provider(code: str) -> BaseSupplierProvider | None:
    """Возвращает экземпляр провайдера поставщика по коду или None, если провайдера нет.

    None означает, что у поставщика нет API-автоматизации: заказ оформляется вручную.
    """

    for app_config in apps.get_app_configs():
        if not app_config.name.startswith('suppliers.') or app_config.name == 'suppliers.common':
            continue
        if app_config.name.split('.')[-1] != code:
            continue

        cached = getattr(app_config, 'supplier_provider', None)
        if cached is not None:
            return cached

        try:
            module = import_module(f'{app_config.name}.provider')
        except ModuleNotFoundError:
            return None

        for attr_name in dir(module):
            attr = getattr(module, attr_name)
            try:
                is_provider = issubclass(attr, BaseSupplierProvider) and attr is not BaseSupplierProvider
            except TypeError:
                continue
            if is_provider:
                instance = attr(app_config=app_config)
                app_config.supplier_provider = instance
                return instance

        return None

    return None
