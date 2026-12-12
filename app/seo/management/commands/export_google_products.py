from seo.feed_export import ProductFeedCommand
from seo.google_feed import write_google_feed


class Command(ProductFeedCommand):
    help = 'Формирует RSS 2.0 для Google Merchant Center'
    filename = 'google-products.xml'
    max_size = 4_000_000_000
    write_feed = staticmethod(write_google_feed)
