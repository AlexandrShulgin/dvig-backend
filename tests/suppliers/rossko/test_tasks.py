from unittest.mock import patch

from django.test import SimpleTestCase

from suppliers.rossko.tasks import publish_catalog_from_schedule_task


class RosskoScheduledTasksTests(SimpleTestCase):
    @patch('suppliers.rossko.tasks.enqueue_registered_etl')
    def test_publish_catalog_queues_registered_etl(self, enqueue):
        publish_catalog_from_schedule_task()

        enqueue.assert_called_once_with(
            slug='RosskoCatalogPublishETL',
            parameters={},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )
