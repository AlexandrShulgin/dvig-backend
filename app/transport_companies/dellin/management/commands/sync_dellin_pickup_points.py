from django.core.management.base import BaseCommand

from transport_companies.dellin.tasks import sync_dellin_pickup_points_task


class Command(BaseCommand):
    help = 'Обновить терминалы Деловых Линий (DELLIN_APPKEY в Constance)'

    def handle(self, *args, **options):
        self.stdout.write(str(sync_dellin_pickup_points_task.run()))
