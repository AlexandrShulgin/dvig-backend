from django.apps import AppConfig


class ShateMConfig(AppConfig):
    name = 'suppliers.shatem'
    verbose_name = 'Шате-М'

    prefix = 'SM'
    catalog_product_source = ('SMProduct', 'article')
