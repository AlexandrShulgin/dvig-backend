from django.apps import AppConfig


class RosskoConfig(AppConfig):
    name = 'suppliers.rossko'
    verbose_name = 'Rossko'

    prefix = 'RS'
    catalog_product_source = ('RSProduct', 'article')
