from django.conf import settings
from django.contrib.gis.geos import Point

from httpx import Client
from celery import shared_task
from celery.utils.log import get_task_logger

from utils.uuid import get_fake_android_uuid3
from common.models import create_or_update_by_id
from utils.user_agent import get_fake_dalvik_user_agent

from .client import APIClient
from .models import JCMark, JCTown, JCModel, JCRegion, JCSeller, JCCountry, JCPartType


logger = get_task_logger(__name__)


@shared_task(ignore_result=True)
def updating_reference_values():
    """Обновление справочных значений"""

    headers: dict = {
        'Accept': 'application/json',
        'Accept-Encoding': 'gzip, deflate',
        'client-type': 'android',
        'Connection': 'keep-alive',
        'Host': 'api.japancar.ru',
        'portal': 'japancar.ru',
        'uid': get_fake_android_uuid3(),
        'User-Agent': get_fake_dalvik_user_agent(),
    }

    with Client(headers=headers, proxy=APIClient.get_proxy()) as client:
        logger.info('Загружаем страны...')
        countries: list[dict] = client.get('https://api.japancar.ru/countries').json()
        countries_map = JCCountry.objects.get_map()
        for country_data in countries:
            country_id: int = int(country_data['id'])
            country_name: str = country_data['name']

            create_or_update_by_id(
                objects_map=countries_map,
                model_cls=JCCountry,
                object_id=country_id,
                data={'name': country_name},
            )

        logger.info('Загружаем регионы...')
        regions: list[dict] = client.get('https://api.japancar.ru/regions').json()
        regions_map = JCRegion.objects.get_map()
        for region_data in regions:
            region_id: int = int(region_data['id'])
            region_name: str = region_data['name']

            create_or_update_by_id(
                objects_map=regions_map,
                model_cls=JCRegion,
                object_id=region_id,
                data={'name': region_name},
            )

        # Загрузка городов
        logger.info('Загружаем города...')
        towns: list[dict] = client.get('https://api.japancar.ru/towns').json()
        towns_map = JCTown.objects.get_map()
        for town_data in towns:
            town_id: int = int(town_data['id'])
            town_id_s_region: int = int(town_data['id_s_region'])
            town_name: str = town_data['name']
            town_latitude: float = float(town_data['latitude'])
            town_longitude: float = float(town_data['longitude'])

            town_region: JCRegion | None = regions_map.get(town_id_s_region)
            if not town_region:
                continue

            create_or_update_by_id(
                objects_map=towns_map,
                model_cls=JCTown,
                object_id=town_id,
                data={
                    'name': town_name,
                    'region_id': town_region.id,
                    'location': Point(x=town_longitude, y=town_latitude, srid=settings.SRID),
                },
            )

        # Загрузка продавцов
        logger.info('Загружаем продавцов...')
        sellers: list[dict] = client.get('https://api.japancar.ru/sellers').json()
        sellers_map = JCSeller.objects.get_map()
        for seller_data in sellers:
            seller_id: int = int(seller_data['id'])
            seller_name: str = seller_data['name']
            seller_id_town: int = int(seller_data['id_town'])
            seller_id_region: int = int(seller_data['id_region'])

            seller_town: JCTown | None = towns_map.get(seller_id_town)
            seller_region: JCRegion | None = regions_map.get(seller_id_region)
            if not seller_region or not seller_town:
                continue

            create_or_update_by_id(
                objects_map=sellers_map,
                model_cls=JCSeller,
                object_id=seller_id,
                data={'name': seller_name, 'region_id': seller_region.id, 'town_id': seller_town.id},
            )

        # Загрузка типов запчастей
        logger.info('Загружаем типы запчастей...')
        part_types: list[dict] = client.get('https://api.japancar.ru/synonyms').json().get('synonyms', [])
        part_types_map = JCPartType.objects.get_map()
        for part_type_data in part_types:
            part_type_id: int = int(part_type_data['id'])
            part_type_name: str = part_type_data['name']

            create_or_update_by_id(
                objects_map=part_types_map,
                model_cls=JCPartType,
                object_id=part_type_id,
                data={'name': part_type_name},
            )

        transport_types: list[str] = ['auto']  # , 'moto', 'pts', 'wheel', 'catalog'

        # Загрузка марок
        logger.info('Загружаем марки...')
        marks_map = JCMark.objects.get_map()
        for transport_type in transport_types:
            marks: list[dict] = client.get(f'https://api.japancar.ru/firms/{transport_type}').json()
            for mark_data in marks:
                mark_id: int = int(mark_data['id'])
                mark_name: str = mark_data['name']
                mark_name_format: str = mark_data['name_format']

                create_or_update_by_id(
                    objects_map=marks_map,
                    model_cls=JCMark,
                    object_id=mark_id,
                    data={'name': mark_name, 'name_format': mark_name_format},
                )

        # Загрузка моделей
        logger.info('Загружаем модели...')
        models_map = JCModel.objects.get_map(field_names=['brand_id', 'id'])
        marks = JCMark.objects.all()
        marks_count = len(marks)
        for transport_type in transport_types:
            for mark_i, mark in enumerate(marks, start=1):
                logger.info(f'  [{mark_i}/{marks_count}] {mark}...')
                models: list[dict] = client.get(f'https://api.japancar.ru/marks/{mark.id}/{transport_type}').json()
                for model_data in models:
                    model_id: int = int(model_data['id'])
                    model_firm_id: int = int(model_data['firm_id'])
                    model_name: str = model_data['name']

                    model_brand: JCMark | None = marks_map.get(model_firm_id)
                    if not model_brand:
                        continue

                    create_or_update_by_id(
                        objects_map=models_map,
                        model_cls=JCModel,
                        object_id=model_id,
                        map_key=(mark.id, model_id),
                        data={'mark_id': mark.id, 'name': model_name},
                    )

        # transport_types: list[str] = ['auto']
        # for transport_type in transport_types:
        #     brands: list[dict] = client.get(url=f'https://api.japancar.ru/partsauto/marks/{transport_type}').json()
        #     for brand in brands:
        #         models: list[dict] = client.get(url=f'https://api.japancar.ru/marks/{brand_id}/{transport_type}').json()
