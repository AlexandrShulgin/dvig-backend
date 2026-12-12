from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('etl', '0002_etl_celery_task_id_etl_queued_at_etl_queued_by_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='etlstep',
            name='processed_count',
            field=models.PositiveBigIntegerField(blank=True, null=True, verbose_name='Обработано строк'),
        ),
    ]
