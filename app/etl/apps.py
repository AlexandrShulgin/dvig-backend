from django.apps import AppConfig


class ETLConfig(AppConfig):
    name = 'etl'
    verbose_name = 'ETL'

    def ready(self):
        from . import checks, signals
