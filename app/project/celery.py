import os

from celery import Celery


os.environ.setdefault(key='DJANGO_SETTINGS_MODULE', value='project.settings')

app = Celery('project')

app.config_from_object(obj='django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


@app.task(bind=True, ignore_result=True)
def debug(self):
    print(f'Request: {self.request!r}')  # noqa: T201


@app.task(ignore_result=True)
def db_vacuum():
    """Оптимизация БД"""

    from django.db import connections

    with connections['default'].cursor() as cursor:
        cursor.execute('VACUUM FULL FREEZE ANALYZE;')
