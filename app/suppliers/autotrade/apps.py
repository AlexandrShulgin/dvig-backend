from django.apps import AppConfig


class AutoTradeConfig(AppConfig):
    name = 'suppliers.autotrade'
    verbose_name = 'AutoTrade'

    prefix = 'AT'
    catalog_product_source = ('ATPart', 'vendor_code')
