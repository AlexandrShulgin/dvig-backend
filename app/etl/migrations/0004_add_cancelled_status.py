from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('etl', '0003_etlstep_processed_count'),
    ]

    operations = [
        migrations.AlterField(
            model_name='etl',
            name='status',
            field=models.CharField(
                choices=[
                    ('new', 'Новый'),
                    ('in_progress', 'В процессе'),
                    ('success', 'Успешно'),
                    ('error', 'Ошибка'),
                    ('cancelled', 'Отменено'),
                ],
                default='new',
                max_length=16,
                verbose_name='Статус',
            ),
        ),
        migrations.AlterField(
            model_name='etlstep',
            name='status',
            field=models.CharField(
                choices=[
                    ('new', 'Новый'),
                    ('in_progress', 'В процессе'),
                    ('success', 'Успешно'),
                    ('error', 'Ошибка'),
                    ('cancelled', 'Отменено'),
                ],
                default='new',
                max_length=16,
                verbose_name='Статус',
            ),
        ),
    ]
