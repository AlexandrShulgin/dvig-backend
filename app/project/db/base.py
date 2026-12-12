from django_prometheus.db.backends.postgis import base as postgis_base


class DatabaseWrapper(postgis_base.DatabaseWrapper):
    """PostGIS-бэкенд (с метриками Prometheus) + автосоздание расширения pg_trgm.

    prepare_database() вызывается при создании тестовой БД — так же Django
    создаёт расширение postgis. Без этого индексы с gin_trgm_ops падают на
    свежей базе, потому что применяются до миграции с TrigramExtension.
    Для боевой БД расширение по-прежнему ставится миграцией geo.0003.
    """

    def prepare_database(self):
        super().prepare_database()

        with self.cursor() as cursor:
            cursor.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
