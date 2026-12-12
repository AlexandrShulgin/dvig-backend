import logging

from django.core.management import BaseCommand, CommandError

from services.telegram.controllers import bot


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Starting local telegram bot'

    def handle(self, *args, **options):
        if not bot:
            raise CommandError('Bot not available')

        bot.polling(skip_pending=True, restart_on_change=True)
