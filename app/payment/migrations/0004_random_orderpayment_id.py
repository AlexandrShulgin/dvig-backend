import secrets

import common.models

from django.db import migrations, models


RANDOM_ID_MIN = 100_000_000
RANDOM_ID_MAX = 999_999_999


def _generate_random_id() -> int:
    return RANDOM_ID_MIN + secrets.randbelow(RANDOM_ID_MAX - RANDOM_ID_MIN + 1)


def _table_exists(cursor, table_name: str) -> bool:
    cursor.execute('SELECT to_regclass(%s)', [table_name])
    return cursor.fetchone()[0] is not None


def _rekey_order_payments(apps, schema_editor):
    connection = schema_editor.connection

    with connection.cursor() as cursor:
        if not _table_exists(cursor, 'payment_orderpayment'):
            return

        cursor.execute('SELECT id FROM payment_orderpayment ORDER BY id')
        old_ids = [row[0] for row in cursor.fetchall()]
        if not old_ids:
            return

        used = set(old_ids)
        mapping = []
        for old_id in old_ids:
            while True:
                new_id = _generate_random_id()
                if new_id not in used:
                    used.add(new_id)
                    mapping.append((old_id, new_id))
                    break

        cursor.execute('SET CONSTRAINTS ALL DEFERRED')
        fk_columns = (
            ('finance_financeoperation', 'payment_id'),
            ('pickup_pickupissuesession', 'payment_id'),
        )
        for old_id, new_id in mapping:
            for table_name, column_name in fk_columns:
                if _table_exists(cursor, table_name):
                    cursor.execute(
                        f'UPDATE "{table_name}" SET "{column_name}" = %s WHERE "{column_name}" = %s',
                        [new_id, old_id],
                    )
            cursor.execute('UPDATE payment_orderpayment SET id = %s WHERE id = %s', [new_id, old_id])


class Migration(migrations.Migration):

    dependencies = [
        ('payment', '0003_remove_savedcard_card_type_savedcard_first6_and_more'),
    ]

    operations = [
        migrations.RunPython(_rekey_order_payments, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='orderpayment',
            name='id',
            field=models.PositiveBigIntegerField(
                default=common.models.generate_random_id,
                editable=False,
                primary_key=True,
                serialize=False,
                verbose_name='ID',
            ),
        ),
    ]
