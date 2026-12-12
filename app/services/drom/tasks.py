from tempfile import TemporaryFile

from django.core.files.base import File
from django.core.files.storage import storages

from celery import shared_task
from celery.utils.log import get_task_logger

from geo.models import City

from .services import write_drom_feed


logger = get_task_logger(__name__)


def get_drom_feed_path(*, city: City) -> str:
    """Возвращает путь XML-фида Drom для города"""

    return f'drom/{city.slug}-{city.id}.xml'


@shared_task(ignore_result=True)
def generate_drom_feed_task(city_id: int):
    """Генерация XML-фида для Дром-а по конкретному городу"""

    city: City = City.objects.get(id=city_id)
    feed_path: str = get_drom_feed_path(city=city)

    logger.info('Генерация XML-фида для Дром: %s', city)

    with TemporaryFile() as feed_file:
        try:
            product_count, file_size = write_drom_feed(city.id, feed_file)
        except Exception:
            logger.exception('Ошибка при генерации фида Дром')
            return

        storage = storages['default']
        if storage.exists(feed_path):
            storage.delete(feed_path)
        feed_file.seek(0)
        storage.save(feed_path, File(feed_file, name=feed_path))

        logger.info(
            'Фид Дром сохранён: %s; товаров в фиде: %s; размер: %s байт',
            feed_path,
            product_count,
            file_size,
        )
