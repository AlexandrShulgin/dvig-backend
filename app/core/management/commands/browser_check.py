from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from utils.browser import browser_page, BrowserServiceError


class Command(BaseCommand):
    help = 'Проверяет подключение к удалённому браузеру Playwright'

    def add_arguments(self, parser):
        parser.add_argument('--url', default='about:blank', help='URL для smoke-проверки')
        parser.add_argument(
            '--timeout', type=int, default=settings.PLAYWRIGHT_TIMEOUT_MS, help='Таймаут в миллисекундах'
        )

    def handle(self, *args, **options):
        try:
            with browser_page(timeout=options['timeout']) as page:
                page.goto(options['url'], wait_until='load', timeout=options['timeout'])
                title = page.title()
        except BrowserServiceError as error:
            raise CommandError(str(error)) from error

        self.stdout.write(self.style.SUCCESS(f'Browser OK: {settings.PLAYWRIGHT_WS_URL}, title={title!r}'))
