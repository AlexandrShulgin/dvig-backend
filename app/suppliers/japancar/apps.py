from django.apps import AppConfig


class JapanCarConfig(AppConfig):
    name = 'suppliers.japancar'
    verbose_name = 'JapanCar'

    prefix = 'JC'
    catalog_product_source = ('JCProduct', 'marking')
