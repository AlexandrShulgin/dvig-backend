import secrets

from django.db import migrations


RANDOM_ID_MIN = 100_000_000
RANDOM_ID_MAX = 999_999_999


def _generate_random_id() -> int:
    return RANDOM_ID_MIN + secrets.randbelow(RANDOM_ID_MAX - RANDOM_ID_MIN + 1)


def _table_exists(cursor, table_name: str) -> bool:
    cursor.execute('SELECT to_regclass(%s)', [table_name])
    return cursor.fetchone()[0] is not None


def _build_mapping(cursor, table_name: str) -> list[tuple[int, int]]:
    if not _table_exists(cursor, table_name):
        return []

    cursor.execute(f'SELECT id FROM "{table_name}" ORDER BY id')
    old_ids = [row[0] for row in cursor.fetchall()]
    used = set(old_ids)
    mapping = []
    for old_id in old_ids:
        while True:
            new_id = _generate_random_id()
            if new_id not in used:
                used.add(new_id)
                mapping.append((old_id, new_id))
                break

    return mapping


def _apply_mapping(cursor, *, parent_table: str, mapping: list[tuple[int, int]], fk_columns: tuple[tuple[str, str], ...]):
    for old_id, new_id in mapping:
        for table_name, column_name in fk_columns:
            if _table_exists(cursor, table_name):
                cursor.execute(
                    f'UPDATE "{table_name}" SET "{column_name}" = %s WHERE "{column_name}" = %s',
                    [new_id, old_id],
                )
        cursor.execute(f'UPDATE "{parent_table}" SET "id" = %s WHERE "id" = %s', [new_id, old_id])


def _rekey_pickup_ids(apps, schema_editor):
    connection = schema_editor.connection

    with connection.cursor() as cursor:
        cursor.execute('SET CONSTRAINTS ALL DEFERRED')

        pickup_point_mapping = _build_mapping(cursor, 'pickup_pickuppoint')
        _apply_mapping(
            cursor,
            parent_table='pickup_pickuppoint',
            mapping=pickup_point_mapping,
            fk_columns=(
                ('fulfillment_fulfillmentunit', 'network_pickup_point_id'),
                ('order_order', 'network_pickup_point_id'),
                ('pickup_pickupissuesession', 'pickup_point_id'),
                ('pickup_pickuppointmembership', 'pickup_point_id'),
                ('pickup_pickuppointsellercontract', 'pickup_point_id'),
                ('pickup_pickuppointworkinghours', 'pickup_point_id'),
                ('pickup_pickupservicecharge', 'pickup_point_id'),
                ('seller_warehousedeliveryschedule', 'pickup_point_id'),
            ),
        )

        issue_session_mapping = _build_mapping(cursor, 'pickup_pickupissuesession')
        _apply_mapping(
            cursor,
            parent_table='pickup_pickupissuesession',
            mapping=issue_session_mapping,
            fk_columns=(('pickup_pickupissuesession_taken_units', 'pickupissuesession_id'),),
        )


class Migration(migrations.Migration):

    dependencies = [
        ('pickup', '0007_pickupissuesession'),
    ]

    operations = [
        migrations.RunPython(_rekey_pickup_ids, migrations.RunPython.noop),
    ]
