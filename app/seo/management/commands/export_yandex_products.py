from seo.feed_export import ProductFeedCommand
from seo.yandex_feed import write_yandex_feed


class Command(ProductFeedCommand):
    help = 'Формирует YML-фид для Яндекс Товаров'
    filename = 'yandex-products.xml'
    max_size = 2_000_000_000
    write_feed = staticmethod(write_yandex_feed)
