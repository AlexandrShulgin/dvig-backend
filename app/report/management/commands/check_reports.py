"""Прогон всех зарегистрированных отчётов с сохранением в БД.

Использование:
    python manage.py check_reports
    python manage.py check_reports --clear  # удалить сгенерированные отчёты после проверки
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from report.models import Report
from report.registry import get_registered_reports


class Command(BaseCommand):
    help = 'Прогоняет все отчёты и сохраняет их в БД'

    def add_arguments(self, parser):
        parser.add_argument(
            '--clear',
            action='store_true',
            help='Удалить все отчёты и их файлы после проверки',
        )

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(is_staff=True).first()
        if not user:
            user = get_user_model().objects.first()
        if not user:
            self.stdout.write(self.style.ERROR('В БД нет пользователей'))
            return

        start = date(2026, 1, 1)
        end = date(2026, 6, 5)
        reports = dict(sorted(get_registered_reports().items()))

        failed = 0
        for slug, cls in reports.items():
            try:
                params = {p.name: p.initial for p in cls.get_parameters() if p.initial is not None}
                params['start_date'] = start
                params['end_date'] = end
                for p in cls.get_parameters():
                    if p.name not in params:
                        name = p.field_class.__name__
                        if 'Choice' in name:
                            params[p.name] = 'all'
                        elif 'Integer' in name:
                            params[p.name] = 25
                wrapper = cls(requested_by=user)
                wrapper.run(**params)
                self.stdout.write(self.style.SUCCESS(f'  OK  {slug}'))
            except Exception as e:
                failed += 1
                self.stdout.write(self.style.ERROR(f'  FAIL {slug}: {type(e).__name__}: {e}'))

        total = len(reports)
        self.stdout.write(f'\n{total - failed}/{total} успешно, {failed} с ошибками')

        if options['clear']:
            count = 0
            for report in Report.objects.iterator():
                if report.result_file:
                    report.result_file.delete(save=False)
                report.delete()
                count += 1
            self.stdout.write(f'Удалено отчётов: {count}')
