from django.apps import AppConfig


class OrderConfig(AppConfig):
    name = 'order'
    verbose_name = 'Заказы'

    def ready(self):
        from . import signals
