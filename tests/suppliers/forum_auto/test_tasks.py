from unittest.mock import patch

from django.test import SimpleTestCase

from suppliers.forum_auto.tasks import refresh_catalog_images_task


class ForumAutoScheduledTasksTests(SimpleTestCase):
    @patch('suppliers.forum_auto.tasks.enqueue_registered_etl')
    def test_refresh_images_queues_registered_etl(self, enqueue):
        refresh_catalog_images_task()

        enqueue.assert_called_once_with(
            slug='ForumAutoImagesETL',
            parameters={},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )
