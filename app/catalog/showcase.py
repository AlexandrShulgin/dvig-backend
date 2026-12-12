from typing import Literal, Annotated

import logging

from urllib.parse import urlsplit

from django.core.cache import cache
from django.utils.translation import override
from django.contrib.humanize.templatetags.humanize import intcomma

from pydantic import Field, ConfigDict, field_validator
from kombu.exceptions import OperationalError

from geo.models import City
from common.schemas import BaseSchema
from seller.services import pluralize_ru


logger = logging.getLogger(__name__)


CITY_OFFERS_REFRESH_INTERVAL = 300
CITY_OFFERS_CACHE_TTL = 3600


def showcase_url(value: str) -> str:
    if '\\' not in value and not any(char.isspace() or ord(char) < 32 for char in value):
        url = urlsplit(value)
        if value.startswith('/') and not value.startswith('//'):
            return value
        if url.scheme == 'https' and url.hostname and url.username is None and url.password is None:
            return value
    raise ValueError('Укажите путь от корня сайта или абсолютный HTTPS URL')


class ShowcaseTileSchema(BaseSchema):
    model_config = ConfigDict(extra='forbid')

    title: str = Field(min_length=1, max_length=128)
    image_url: str = Field(max_length=2048, description='Путь от корня сайта или абсолютный HTTPS URL')
    width: int = Field(default=208, ge=1, le=1200, description='Ширина изображения и относительный вес в ряду')
    show_title: bool = Field(default=True, description='Рисовать заголовок поверх карточки')

    _validate_image_url = field_validator('image_url')(showcase_url)


class ShowcaseLinkSchema(ShowcaseTileSchema):
    type: Literal['link']
    href: str = Field(max_length=2048, description='Путь от корня сайта или абсолютный HTTPS URL')

    _validate_href = field_validator('href')(showcase_url)


class ShowcaseAllCategoriesSchema(ShowcaseTileSchema):
    type: Literal['all_categories']


ShowcaseTile = Annotated[ShowcaseLinkSchema | ShowcaseAllCategoriesSchema, Field(discriminator='type')]


class ShowcaseCategoriesSchema(BaseSchema):
    rows: list[Annotated[list[ShowcaseTile], Field(min_length=1, max_length=12)]] = Field(max_length=12)


class CategoryShowcaseSchema(BaseSchema):
    """Настройки блока категорий для витрины"""

    model_config = ConfigDict(extra='forbid')

    title: str = Field(min_length=1, max_length=128)
    subtitle: str | None = Field(default=None, max_length=256, description='null скрывает подзаголовок')
    offers_count_pending: bool = Field(default=False, description='Счётчик ещё не рассчитан. Можно повторить запрос')
    categories: ShowcaseCategoriesSchema


def default_category_showcase() -> dict:
    rows = (
        (
            ('Шины и диски', 'tires', 'shiny-i-diski', 208),
            ('Масла и смазки', 'oils', 'masla-i-smazki', 208),
            ('Двигатель', 'engine', 'dvigatel', 208),
            ('Электрика и электроника', 'electrics', 'elektrika-i-elektronika', 208),
            ('Тормозная система', 'brakes', 'tormoznaya-sistema', 208),
            ('Подвеска', 'suspension', 'podveska', 156),
        ),
        (
            ('Аксессуары', 'accessories', 'aksessuary', 156),
            ('Фары и освещение', 'lights', 'fary-i-osveshchenie', 208),
            ('Кузов', 'body', 'kuzov', 208),
            ('Трансмиссия', 'transmission', 'transmissiya', 208),
            ('Инструмент и оборудование', 'tools', 'instrument-i-oborudovanie', 208),
        ),
    )
    tiles = [
        [
            {
                'type': 'link',
                'title': title,
                'image_url': f'/assets/desk-tiles/{image}.png',
                'href': f'/catalog/{slug}',
                'width': width,
                'show_title': False,
            }
            for title, image, slug, width in row
        ]
        for row in rows
    ]
    tiles[-1].append(
        {
            'type': 'all_categories',
            'title': 'Все категории',
            'image_url': '/assets/desk-tiles/all.png',
            'show_title': False,
        }
    )
    return {'title': 'Здесь находят хорошие запчасти', 'subtitle': None, 'categories': {'rows': tiles}}


def city_offers_cache_key(city_id: int) -> str:
    return f'catalog:showcase:city-offers:{city_id}'


def city_offers_subtitle(city: City) -> tuple[str, bool]:
    """Возвращает подзаголовок и признак ожидания первого подсчёта"""

    from .tasks import refresh_showcase_city_offers_task

    key = city_offers_cache_key(city.pk)
    count = cache.get(key)
    if cache.add(f'{key}:refresh', True, timeout=CITY_OFFERS_REFRESH_INTERVAL):
        try:
            refresh_showcase_city_offers_task.apply_async(
                args=(city.pk,), expires=CITY_OFFERS_REFRESH_INTERVAL, retry=False
            )
        except OperationalError:
            logger.exception('Could not schedule showcase offer count for city %s', city.pk)

    city_location = city.name_loct or City.generate_name_loct(city.name)

    if count is None or count == 0:
        return f'Предложения {city_location}', False

    word = pluralize_ru(count, ('предложение', 'предложения', 'предложений'))
    with override('ru'):
        return f'{intcomma(count)} {word} {city_location}', False
