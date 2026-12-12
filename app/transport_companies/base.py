from django.apps import apps, AppConfig


class BaseTransportCompany:
    """Базовый класс транспортной компании"""

    def __init__(self, *, app_config: AppConfig | None = None):
        self.app_config = app_config or apps.get_containing_app_config(self.__class__.__module__)

    @property
    def code(self) -> str:
        return self.app_config.label if self.app_config else ''

    @property
    def name(self) -> str:
        return str(self.app_config.verbose_name) if self.app_config else self.__class__.__name__

    def get_tracking_url(self, tracking_number: str) -> str | None:
        """URL для отслеживания заказа. None если нет поддержки"""
        raise NotImplementedError(f'{self.name}: получение ссылки для отслеживания заказа не реализовано')

    def get_order_info(self, tracking_number: str) -> dict:
        """Получить информацию о заказе по трек-номеру (NotImplemented)"""
        raise NotImplementedError(f'{self.name}: получение информации о заказе не реализовано')
