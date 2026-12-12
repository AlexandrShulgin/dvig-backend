from django.db import models, migrations
from django.contrib.postgres.operations import AddIndexConcurrently


class RetryableAddIndexConcurrently(AddIndexConcurrently):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.collect_sql:
            super().database_forwards(app_label, schema_editor, from_state, to_state)
            return

        self._ensure_not_in_transaction(schema_editor)
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return

        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT indisvalid FROM pg_index
                WHERE indexrelid = to_regclass(%s) AND indrelid = to_regclass(%s)
                """,
                [self.index.name, model._meta.db_table],
            )
            existing = cursor.fetchone()
            if existing == (True,):
                return

            cursor.execute("SELECT current_setting('statement_timeout')")
            (timeout,) = cursor.fetchone()
            cursor.execute("SELECT set_config('statement_timeout', '0', false)")
            try:
                # PostgreSQL оставляет невалидный индекс после отмены CREATE INDEX CONCURRENTLY.
                if existing is not None:
                    schema_editor.remove_index(model, self.index, concurrently=True)
                schema_editor.add_index(model, self.index, concurrently=True)
            finally:
                if not cursor.connection.closed:
                    cursor.execute("SELECT set_config('statement_timeout', %s, false)", [timeout])


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('rossko', '0005_rsmarketgroup_service_default'),
    ]

    operations = [
        RetryableAddIndexConcurrently(
            model_name='rsproduct',
            index=models.Index(
                fields=['id'],
                condition=(
                    models.Q(raw_crosses__pair__0__isnull=False)
                    | models.Q(raw_crosses__crosses__contains=[{'crossType': 'PairDetail'}])
                    | models.Q(raw_crosses__crosses__contains=[{'isPair': True}])
                ),
                name='rossko_pair_snapshot_idx',
            ),
        ),
    ]
