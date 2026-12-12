from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('autotrade', '0010_atpart_analogues'),
    ]

    operations = [
        migrations.DeleteModel(
            name='ATAvailability',
        ),
    ]
