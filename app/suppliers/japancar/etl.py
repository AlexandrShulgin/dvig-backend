from typing import Any

from time import monotonic

from django import forms
from django.conf import settings
from django.contrib.gis.geos import Point

from httpx import Client

from utils.uuid import get_fake_android_uuid3
from etl.wrapper import flow, ETLWrapper, ETLParameter
from etl.registry import register_etl
from common.models import create_or_update_by_id
from utils.user_agent import get_fake_dalvik_user_agent

from .client import APIClient
from .models import JCMark, JCTown, JCModel, JCRegion, JCSeller, JCCountry, JCPartType
from .importer import import_japancar_seller


JAPANCAR_API_BASE_URL = 'https://api.japancar.ru'
JAPANCAR_TRANSPORT_TYPES = ('auto',)


@register_etl
class JapanCarProductsETL(ETLWrapper):
    """Загрузка товаров JapanCar в аккаунт привязанного продавца"""

    concurrency_key = 'supplier:japancar'
    input_parameters = (
        ETLParameter(
            name='jc_seller_id',
            field_class=forms.IntegerField,
            label='ID продавца JapanCar',
            field_kwargs={'min_value': 1},
        ),
        ETLParameter(
            name='max_products',
            field_class=forms.IntegerField,
            label='Лимит товаров',
            required=False,
            field_kwargs={'min_value': 1},
            help_text='Пусто — полный импорт. При указании лимита отсутствующие товары не отключаются.',
        ),
    )

    def start(self, *, jc_seller_id, max_products=None, export_only=False, **kwargs):
        self.jc_seller_id = int(jc_seller_id)
        self.max_products = int(max_products) if max_products is not None else None
        self.export_only = export_only
        self._last_progress_at = 0
        return self.run()

    def report_import_progress(self, stats):
        self._raise_if_cancelled()
        now = monotonic()
        if now - self._last_progress_at < 5:
            return
        self._last_progress_at = now
        self.current_step.update_processed_count(stats.seen)
        self.current_step.add_log(
            f'Обработано: {stats.seen}, сохранено JapanCar: {stats.raw_saved}, '
            f'опубликовано: {stats.published}, пропущено: {stats.skipped}, ошибок фото: {stats.photo_errors}'
        )

    @flow(step=1)
    def flow_import(self, items):
        """Импорт товаров продавца JapanCar"""

        from dataclasses import asdict

        self._raise_if_cancelled()
        self.current_step.add_log(
            f'Продавец JapanCar: {self.jc_seller_id}. Режим выгрузки: {self.export_only}. '
            'Получаем товары и HTML карточек через прокси.'
        )
        stats = import_japancar_seller(
            self.jc_seller_id,
            max_products=self.max_products,
            export_only=self.export_only,
            report_progress=self.report_import_progress,
        )
        self.current_step.update_processed_count(stats.seen)
        if self.export_only and (stats.skipped or stats.photo_errors):
            self.mark_partial(f'Пропущено карточек: {stats.skipped}. Ошибок при обработке фото: {stats.photo_errors}.')
        return asdict(stats)


@register_etl
class JapanCarCatalogFitmentsETL(ETLWrapper):
    """Публикация сопоставленных применимостей JapanCar в каталог"""

    input_parameters = (
        ETLParameter(
            name='jc_seller_id',
            field_class=forms.IntegerField,
            label='ID продавца JapanCar',
            required=False,
            field_kwargs={'min_value': 1},
        ),
    )

    def start(self, *, jc_seller_id=None, **kwargs):
        self.jc_seller_id = jc_seller_id
        return self.run()

    @flow(step=1)
    def flow_sync(self, items):
        """Сопоставление автомобилей и публикация применимостей"""

        from dataclasses import asdict

        from .importer import sync_japancar_fitments, sync_japancar_vehicle_models_by_name

        self._raise_if_cancelled()
        models = sync_japancar_vehicle_models_by_name()
        fitments = sync_japancar_fitments(jc_seller_id=self.jc_seller_id)
        return {'models': asdict(models), 'fitments': asdict(fitments)}


class JapanCarReferenceETL(ETLWrapper):
    """Базовый ETL для справочников"""

    endpoint: str | None = None

    @staticmethod
    def build_headers() -> dict[str, str]:
        return {
            'Accept': 'application/json',
            'Accept-Encoding': 'gzip, deflate',
            'client-type': 'android',
            'Connection': 'keep-alive',
            'Host': 'api.japancar.ru',
            'portal': 'japancar.ru',
            'uid': get_fake_android_uuid3(),
            'User-Agent': get_fake_dalvik_user_agent(),
        }

    def get_client(self) -> Client:
        return Client(headers=self.build_headers(), proxy=APIClient.get_proxy())

    def get_json(self, client: Client, endpoint: str | None = None) -> Any:
        endpoint = endpoint or self.endpoint
        if not endpoint:
            raise ValueError('JapanCar endpoint is not configured')

        response = client.get(f'{JAPANCAR_API_BASE_URL}{endpoint}')
        response.raise_for_status()
        return response.json()

    def start(self, *args, **kwargs):
        """Запуск ETL"""

        return self.run()


@register_etl
class JapanCarCountriesETL(JapanCarReferenceETL):
    """Загрузка стран"""

    endpoint = '/countries'

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка стран"""

        with self.get_client() as client:
            return self.get_json(client)

    @flow(step=2)
    def flow_save(self, countries: list[dict]):
        """Сохранение стран"""

        countries_map = JCCountry.objects.get_map()
        for country_data in countries:
            country_id = int(country_data['id'])
            country_name = country_data['name']

            create_or_update_by_id(
                objects_map=countries_map,
                model_cls=JCCountry,
                object_id=country_id,
                data={'name': country_name},
            )

        return {'loaded': len(countries)}


@register_etl
class JapanCarRegionsETL(JapanCarReferenceETL):
    """Загрузка регионов"""

    endpoint = '/regions'

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка регионов"""

        with self.get_client() as client:
            return self.get_json(client)

    @flow(step=2)
    def flow_save(self, regions: list[dict]):
        """Сохранение регионов"""

        regions_map = JCRegion.objects.get_map()
        for region_data in regions:
            region_id = int(region_data['id'])
            region_name = region_data['name']

            create_or_update_by_id(
                objects_map=regions_map,
                model_cls=JCRegion,
                object_id=region_id,
                data={'name': region_name},
            )

        return {'loaded': len(regions)}


@register_etl
class JapanCarTownsETL(JapanCarReferenceETL):
    """Загрузка городов"""

    endpoint = '/towns'

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка городов"""

        with self.get_client() as client:
            return self.get_json(client)

    @flow(step=2)
    def flow_save(self, towns: list[dict]):
        """Сохранение городов"""

        skipped_count = 0
        towns_map = JCTown.objects.get_map()
        regions_map = JCRegion.objects.get_map()

        for town_data in towns:
            town_id = int(town_data['id'])
            town_region_id = int(town_data['id_s_region'])
            town_name = town_data['name']
            town_latitude = float(town_data['latitude'])
            town_longitude = float(town_data['longitude'])

            town_region = regions_map.get(town_region_id)
            if not town_region:
                skipped_count += 1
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

        return {'loaded': len(towns) - skipped_count, 'skipped': skipped_count}


@register_etl
class JapanCarSellersETL(JapanCarReferenceETL):
    """Загрузка продавцов"""

    endpoint = '/sellers'

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка продавцов"""

        with self.get_client() as client:
            return self.get_json(client)

    @flow(step=2)
    def flow_save(self, sellers: list[dict]):
        """Сохранение продавцов"""

        skipped_count = 0
        sellers_map = JCSeller.objects.get_map()
        towns_map = JCTown.objects.get_map()
        regions_map = JCRegion.objects.get_map()

        for seller_data in sellers:
            seller_id = int(seller_data['id'])
            seller_name = seller_data['name']
            seller_town_id = int(seller_data['id_town'])
            seller_region_id = int(seller_data['id_region'])

            seller_town = towns_map.get(seller_town_id)
            seller_region = regions_map.get(seller_region_id)
            if not seller_town or not seller_region:
                skipped_count += 1
                continue

            create_or_update_by_id(
                objects_map=sellers_map,
                model_cls=JCSeller,
                object_id=seller_id,
                data={'name': seller_name, 'region_id': seller_region.id, 'town_id': seller_town.id},
            )

        return {'loaded': len(sellers) - skipped_count, 'skipped': skipped_count}


@register_etl
class JapanCarPartTypesETL(JapanCarReferenceETL):
    """Загрузка типов запчастей"""

    endpoint = '/synonyms'

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка типов запчастей"""

        with self.get_client() as client:
            return self.get_json(client).get('synonyms', [])

    @flow(step=2)
    def flow_save(self, part_types: list[dict]):
        """Сохранение типов запчастей"""

        part_types_map = JCPartType.objects.get_map()
        for part_type_data in part_types:
            part_type_id = int(part_type_data['id'])
            part_type_name = part_type_data['name']

            create_or_update_by_id(
                objects_map=part_types_map,
                model_cls=JCPartType,
                object_id=part_type_id,
                data={'name': part_type_name},
            )

        return {'loaded': len(part_types)}


@register_etl
class JapanCarMarksETL(JapanCarReferenceETL):
    """Загрузка марок"""

    transport_types = JAPANCAR_TRANSPORT_TYPES

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка марок"""

        marks: list[dict] = []
        with self.get_client() as client:
            for transport_type in self.transport_types:
                marks.extend(self.get_json(client, f'/firms/{transport_type}'))

        return marks

    @flow(step=2)
    def flow_save(self, marks: list[dict]):
        """Сохранение марок"""

        marks_map = JCMark.objects.get_map()
        for mark_data in marks:
            mark_id = int(mark_data['id'])
            mark_name = mark_data['name']
            mark_name_format = mark_data['name_format']

            create_or_update_by_id(
                objects_map=marks_map,
                model_cls=JCMark,
                object_id=mark_id,
                data={'name': mark_name, 'name_format': mark_name_format},
            )

        return {'loaded': len(marks)}


@register_etl
class JapanCarModelsETL(JapanCarReferenceETL):
    """Загрузка моделей"""

    transport_types = JAPANCAR_TRANSPORT_TYPES

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка моделей"""

        marks = list(JCMark.objects.all())
        marks_count = len(marks)
        models: list[dict] = []

        with self.get_client() as client:
            for transport_type in self.transport_types:
                for mark_index, mark in enumerate(marks, start=1):
                    self.logger.info('[%s/%s] %s...', mark_index, marks_count, mark)
                    models.extend(
                        {
                            **model_data,
                            '_mark_id': mark.id,
                        }
                        for model_data in self.get_json(client, f'/marks/{mark.id}/{transport_type}')
                    )

        return models

    @flow(step=2)
    def flow_save(self, models: list[dict]):
        """Сохранение моделей"""

        skipped_count = 0
        marks_map = JCMark.objects.get_map()
        models_map = JCModel.objects.get_map(field_names=['mark_id', 'id'])

        for model_data in models:
            model_id = int(model_data['id'])
            model_firm_id = int(model_data['firm_id'])
            model_mark_id = int(model_data['_mark_id'])
            model_name = model_data['name']

            model_mark = marks_map.get(model_firm_id)
            if not model_mark:
                skipped_count += 1
                continue

            create_or_update_by_id(
                objects_map=models_map,
                model_cls=JCModel,
                object_id=model_id,
                map_key=(model_mark_id, model_id),
                data={'mark_id': model_mark_id, 'name': model_name},
            )

        return {'loaded': len(models) - skipped_count, 'skipped': skipped_count}
