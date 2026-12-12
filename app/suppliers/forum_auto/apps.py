from django.apps import AppConfig


class ForumAutoConfig(AppConfig):
    name = 'suppliers.forum_auto'
    verbose_name = 'ForumAuto'

    prefix = 'FA'
    catalog_product_source = ('FAProduct', 'article')
