import gzip
import json
import time

from io import StringIO
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.db import connection, transaction, IntegrityError
from django.test import TestCase, RequestFactory, SimpleTestCase
from django.contrib import admin as django_admin
from django.test.utils import CaptureQueriesContext
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.contrib.admin.views.main import SEARCH_VAR

from vehicle.models import (
    Body,
    Mark,
    Model,
    Engine,
    Generation,
    Modification,
    BodyCodeAlias,
    Complectation,
)
from vehicle.services.body_codes import normalize_body_code
from vehicle.management.commands.vehicle_load_from_json import Command


User = get_user_model()


class AdminUser:
    is_active = True
    is_staff = True
    is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True


def make_vehicle_payload(complectation_name: str = '2.4 AT CL240', models=None):
    return {
        'id': 42,
        'name': 'Daewoo',
        'url': '/catalog/daewoo/',
        'models': [
            {
                'url': '/catalog/daewoo/alpheon/',
                'name': 'Alpheon',
                'generations': [
                    {
                        'id': 3274,
                        'url': '/catalog/daewoo/alpheon/g_3274/',
                        'title': 'Daewoo Alpheon (V300)\r\n04.2010 - 10.2015',
                        'generationInfo': '1 поколение, рестайлинг',
                        'frameTypes': 'Седан',
                        'groupSlug': 'south-korea',
                        'groupShort': 'Для Южной Кореи',
                        'complectations': [
                            {
                                'name': complectation_name,
                                'url': '/catalog/daewoo/alpheon/1001/',
                                'specifications': {
                                    'Основные параметры': [
                                        {'name': 'Название комплектации', 'value': complectation_name},
                                        {'name': 'Тип привода', 'value': 'Передний'},
                                        {'name': 'Тип трансмиссии', 'value': 'АКПП 6'},
                                        {'name': 'Объем двигателя, куб.см', 'value': '2384'},
                                        {'name': 'Марка кузова', 'value': 'V300'},
                                    ],
                                    'Двигатель, коробка передач и рулевое управление': [
                                        {'name': 'Марка двигателя', 'value': 'LAF'},
                                        {'name': 'Используемое топливо', 'value': 'Бензин АИ-95'},
                                        {
                                            'name': 'Максимальная мощность, л.с. (кВт) при об./мин.',
                                            'value': '181 (133) / 6700',
                                        },
                                    ],
                                },
                            }
                        ],
                    }
                ],
            }
        ],
    } | ({'models': models} if models is not None else {})


class VehicleDromParserTests(SimpleTestCase):
    def test_parse_info_supports_restyling_number(self):
        """Проверяет разбор поколения и номера рестайлинга из текста Drom."""

        self.assertEqual(Command.parse_info('1 поколение'), second=(1, False, 0, 'Дорестайлинг'))
        self.assertEqual(Command.parse_info('1 поколение, рестайлинг'), second=(1, True, 1, 'Рестайлинг'))
        self.assertEqual(Command.parse_info('1 поколение, 2-й рестайлинг'), second=(1, True, 2, '2-й рестайлинг'))

    def test_parse_title_and_years(self):
        """Проверяет разбор заголовка поколения, кодов семейства и периода выпуска."""

        headline, period, family_codes = Command.parse_title('Daewoo Alpheon (V300)\r\n04.2010 - 10.2015')

        self.assertEqual(headline, second='Daewoo Alpheon (V300)')
        self.assertEqual(period, second='04.2010 - 10.2015')
        self.assertEqual(family_codes, second=['V300'])
        self.assertEqual(Command.parse_years(period), second=(2010, 2015))
        self.assertEqual(Command.parse_years('2018 - н.в.'), second=(2018, None))

    def test_parse_body_fuel_transmission_drive_and_drom_id(self):
        """Проверяет нормализацию кузова, топлива, трансмиссии, привода и Drom ID."""

        self.assertEqual(Command.parse_body_type('Хэтчбек 5 дв.'), second=('Хэтчбек', 5))
        self.assertEqual(Command.normalize_fuel('Дизельное топливо'), second='diesel')
        self.assertEqual(Command.parse_transmission('АКПП 6'), second=('automatic', 6))
        self.assertEqual(Command.normalize_drive('Полный (4WD)'), second='awd')
        self.assertEqual(Command.parse_drom_id_from_url('/catalog/daewoo/alpheon/1001/'), second=1001)

    def test_normalize_body_code_trims_drom_prefixes_and_suffixes(self):
        """Проверяет очистку кузовных кодов от технических префиксов и suffix-частей Drom."""

        self.assertEqual(normalize_body_code('V300'), second='V300')
        self.assertEqual(normalize_body_code('E-AE101'), second='AE101')
        self.assertEqual(normalize_body_code('AE101-ATMEK'), second='AE101')
        self.assertEqual(normalize_body_code('E-AE100-ATMGK'), second='AE100')
        self.assertEqual(normalize_body_code('6559-7'), second='7')
        self.assertEqual(normalize_body_code('ZAA-ZE1'), second='ZE1')
        self.assertEqual(normalize_body_code('6AA-ZVW60'), second='ZVW60')
        self.assertEqual(normalize_body_code('5LA-AXAP54'), second='AXAP54')
        self.assertEqual(normalize_body_code('HBD-HA36V'), second='HA36V')
        self.assertEqual(normalize_body_code('M-CA71V'), second='CA71V')
        self.assertEqual(normalize_body_code('ВАЗ-2108'), second='2108')
        self.assertEqual(normalize_body_code('GAZ-24'), second='24')
        self.assertEqual(normalize_body_code('EU-W124'), second='W124')


class VehicleDromImportTests(TestCase):
    def write_payload(self, directory: str, payload: dict):
        Path(directory, 'Daewoo.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')

    def import_payload(self, payload: dict):
        stdout = StringIO()
        with TemporaryDirectory() as directory:
            self.write_payload(directory=directory, payload=payload)
            call_command('vehicle_load_from_json', directory, stdout=stdout)
        return stdout.getvalue()

    def test_import_is_idempotent_and_updates_complectation(self):
        """Проверяет идемпотентность импорта и обновление комплектации по Drom ID."""

        self.import_payload(make_vehicle_payload())
        vehicle_models = (Mark, Model, Generation, Body, Engine, Modification, Complectation)
        original_ids = {model: list(model.objects.values_list('pk', flat=True)) for model in vehicle_models}
        self.import_payload(make_vehicle_payload(complectation_name='2.4 AT Updated'))
        for model in vehicle_models:
            with self.subTest(model=model.__name__):
                self.assertEqual(list(model.objects.values_list('pk', flat=True)), original_ids[model])

        self.assertEqual(Mark.objects.count(), second=1)
        self.assertEqual(Model.objects.count(), second=1)
        self.assertEqual(Complectation.objects.count(), second=1)

        complectation = Complectation.objects.select_related(
            'modification',
            'modification__body',
            'modification__engine',
        ).get(drom_id=1001)
        self.assertEqual(complectation.name, second='2.4 AT Updated')
        self.assertEqual(complectation.modification.body.code, second='V300')
        self.assertEqual(BodyCodeAlias.objects.get().raw_code, second='V300')
        self.assertEqual(complectation.modification.engine.code, second='LAF')
        self.assertEqual(complectation.modification.engine.fuel, second='gasoline')
        self.assertEqual(complectation.modification.transmission, second='automatic')
        self.assertEqual(complectation.modification.transmission_steps, second=6)
        self.assertEqual(complectation.modification.drive, second='front')
        self.assertEqual(complectation.modification.power_hp, second=181)
        self.assertIn(member='Основные параметры', container=complectation.specifications)

    def test_import_keeps_same_name_complectations_with_different_drom_ids(self):
        """Проверяет, что одинаковые названия комплектаций не склеиваются при разных Drom ID."""

        payload = make_vehicle_payload()
        duplicate = deepcopy(payload['models'][0]['generations'][0]['complectations'][0])
        duplicate['url'] = '/catalog/daewoo/alpheon/1002/'
        payload['models'][0]['generations'][0]['complectations'].append(duplicate)

        self.import_payload(payload)

        self.assertEqual(Complectation.objects.count(), second=2)
        self.assertEqual(set(Complectation.objects.values_list('drom_id', flat=True)), {1001, 1002})

    def test_import_keeps_engine_codes_with_same_slug(self):
        """Проверяет уникализацию slug двигателя при конфликте нормализованных кодов."""

        Engine.objects.create(code='ARE BES', slug='are-bes')
        payload = make_vehicle_payload()
        engine_specs = payload['models'][0]['generations'][0]['complectations'][0]['specifications'][
            'Двигатель, коробка передач и рулевое управление'
        ]
        for spec in engine_specs:
            if spec['name'] == 'Марка двигателя':
                spec['value'] = 'ARE-BES'

        self.import_payload(payload)

        self.assertEqual(Engine.objects.count(), second=2)
        imported_engine = Engine.objects.get(code='ARE-BES')
        self.assertNotEqual(imported_engine.slug, second='are-bes')
        self.assertTrue(imported_engine.slug.startswith('are-bes-'))

    def test_import_marks_missing_body_code_as_synthetic(self):
        """Проверяет synthetic body code, когда в данных Drom нет марки кузова."""

        payload = make_vehicle_payload()
        main_specs = payload['models'][0]['generations'][0]['complectations'][0]['specifications']['Основные параметры']
        payload['models'][0]['generations'][0]['complectations'][0]['specifications']['Основные параметры'] = [
            spec for spec in main_specs if spec['name'] != 'Марка кузова'
        ]

        self.import_payload(payload)

        body = Body.objects.get()
        self.assertTrue(body.is_code_synthetic)
        self.assertEqual(body.public_code, second='')
        self.assertNotEqual(body.code, second=body.body_type.full_name)
        self.assertEqual(BodyCodeAlias.objects.count(), second=0)

    def test_import_normalizes_body_code_and_merges_duplicate_bodies(self):
        """Проверяет слияние кузовов, которые отличаются только сырым кодом Drom."""

        payload = make_vehicle_payload()
        complectations = payload['models'][0]['generations'][0]['complectations']
        complectations[0]['specifications']['Основные параметры'] = [
            {'name': 'Название комплектации', 'value': '2.4 AT First'},
            {'name': 'Тип привода', 'value': 'Передний'},
            {'name': 'Тип трансмиссии', 'value': 'АКПП 6'},
            {'name': 'Объем двигателя, куб.см', 'value': '2384'},
            {'name': 'Марка кузова', 'value': 'E-AE101'},
        ]
        duplicate = deepcopy(complectations[0])
        duplicate['name'] = '2.4 AT Second'
        duplicate['url'] = '/catalog/daewoo/alpheon/1002/'
        for spec in duplicate['specifications']['Основные параметры']:
            if spec['name'] == 'Название комплектации':
                spec['value'] = duplicate['name']
            if spec['name'] == 'Марка кузова':
                spec['value'] = 'E-AE101-ATMEK'
        complectations.append(duplicate)

        self.import_payload(payload)

        body = Body.objects.get()
        self.assertEqual(body.code, second='AE101')
        self.assertEqual(Modification.objects.count(), second=1)
        self.assertEqual(Complectation.objects.count(), second=2)
        self.assertEqual(
            set(BodyCodeAlias.objects.values_list('raw_code', flat=True)),
            {'E-AE101', 'E-AE101-ATMEK'},
        )

    def test_normalize_body_codes_command_merges_existing_duplicates(self):
        """Проверяет команду миграции существующих дублей кузовных кодов в канонический кузов."""

        self.import_payload(make_vehicle_payload())
        original_body = Body.objects.select_related('generation', 'body_type').get()
        original_modification = Modification.objects.select_related('stage', 'engine').get()

        first_body = Body.objects.create(
            generation=original_body.generation,
            body_type=original_body.body_type,
            code='E-AE101',
            slug='e-ae101',
        )
        second_body = Body.objects.create(
            generation=original_body.generation,
            body_type=original_body.body_type,
            code='E-AE101-ATMEK',
            slug='e-ae101-atmek',
        )
        first_modification = Modification.objects.create(
            stage=original_modification.stage,
            body=first_body,
            engine=original_modification.engine,
            transmission=original_modification.transmission,
            drive=original_modification.drive,
        )
        second_modification = Modification.objects.create(
            stage=original_modification.stage,
            body=second_body,
            engine=original_modification.engine,
            transmission=original_modification.transmission,
            drive=original_modification.drive,
        )
        Complectation.objects.create(modification=first_modification, drom_id=2001, name='First')
        Complectation.objects.create(modification=second_modification, drom_id=2002, name='Second')

        call_command('vehicle_normalize_body_codes', stdout=StringIO())

        canonical_body = Body.objects.get(generation=original_body.generation, code='AE101')
        second_body.refresh_from_db()

        self.assertFalse(second_body.is_active)
        self.assertEqual(Modification.objects.filter(body=canonical_body).count(), second=1)
        self.assertEqual(Complectation.objects.filter(modification__body=canonical_body).count(), second=2)
        self.assertEqual(
            set(BodyCodeAlias.objects.filter(body=canonical_body).values_list('raw_code', flat=True)),
            {'E-AE101', 'E-AE101-ATMEK'},
        )

    def test_import_continues_after_broken_complectation_transaction(self):
        """Проверяет, что импорт продолжает следующие комплектации после сбоя в savepoint."""

        payload = make_vehicle_payload()
        duplicate = deepcopy(payload['models'][0]['generations'][0]['complectations'][0])
        duplicate['name'] = '2.4 AT Second'
        duplicate['url'] = '/catalog/daewoo/alpheon/1002/'
        duplicate['specifications']['Основные параметры'][0]['value'] = '2.4 AT Second'
        payload['models'][0]['generations'][0]['complectations'].append(duplicate)

        original_upsert = Command._upsert_complectation
        calls = {'count': 0}

        def broken_once(command, *args, **kwargs):
            calls['count'] += 1
            if calls['count'] == 1:
                transaction.set_rollback(True)
                raise IntegrityError('simulated broken transaction')
            return original_upsert(command, *args, **kwargs)

        with patch.object(Command, '_upsert_complectation', broken_once):
            with self.assertLogs(level='ERROR'):  # Что б не светить ошибкой в лог
                output = self.import_payload(payload)

        self.assertIn(member='errors=1', container=output)
        self.assertEqual(Complectation.objects.count(), second=1)
        self.assertEqual(Complectation.objects.get().drom_id, second=1002)

    def test_import_deactivates_missing_records_only_inside_imported_mark(self):
        """Проверяет, что деактивация отсутствующих моделей ограничена импортируемой маркой."""

        self.import_payload(make_vehicle_payload())
        other_mark = Mark.objects.create(name='Other', slug='other', is_active=True)
        other_model = Model.objects.create(mark=other_mark, name='Other model', slug='other-model', is_active=True)

        self.import_payload(make_vehicle_payload(models=[]))

        self.assertFalse(Model.objects.get(mark__name='Daewoo', name='Alpheon').is_active)
        other_model.refresh_from_db()
        self.assertTrue(other_model.is_active)


class VehicleFixtureDumpTests(TestCase):
    def write_payload(self, directory: str, payload: dict):
        Path(directory, 'Daewoo.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')

    def import_payload(self, payload: dict):
        stdout = StringIO()
        with TemporaryDirectory() as directory:
            self.write_payload(directory=directory, payload=payload)
            call_command('vehicle_load_from_json', directory, stdout=stdout)
        return stdout.getvalue()

    def test_dump_fixtures_splits_complectations_into_chunks(self):
        """Проверяет выгрузку core fixture и разбиение комплектаций на gzip-чанки."""

        payload = make_vehicle_payload()
        complectations = payload['models'][0]['generations'][0]['complectations']
        for index in range(2, 5):
            duplicate = deepcopy(complectations[0])
            duplicate['name'] = f'2.4 AT Variant {index}'
            duplicate['url'] = f'/catalog/daewoo/alpheon/100{index}/'
            duplicate['specifications']['Основные параметры'][0]['value'] = duplicate['name']
            complectations.append(duplicate)

        self.import_payload(payload)

        with TemporaryDirectory() as directory:
            output = StringIO()
            call_command(
                'vehicle_dump_fixtures',
                directory,
                chunks=2,
                prefix='vehicle.test',
                stdout=output,
            )
            output_directory = Path(directory)
            core_path = output_directory / 'vehicle.test.core.json.gz'
            complectation_paths = sorted(output_directory.glob('vehicle.test.complectations.*.json.gz'))

            self.assertTrue(core_path.exists())
            self.assertEqual(len(complectation_paths), second=2)
            self.assertIn(member='complectations=2', container=output.getvalue())

            with gzip.open(core_path, mode='rt', encoding='utf-8') as file:
                core_data = json.load(file)
            self.assertTrue(core_data)
            self.assertNotIn('vehicle.complectation', {item['model'] for item in core_data})

            dumped_complectation_count = 0
            for file_path in complectation_paths:
                with gzip.open(file_path, mode='rt', encoding='utf-8') as file:
                    chunk_data = json.load(file)
                self.assertTrue(chunk_data)
                self.assertEqual({item['model'] for item in chunk_data}, {'vehicle.complectation'})
                dumped_complectation_count += len(chunk_data)

            self.assertEqual(dumped_complectation_count, second=4)


class VehicleAdminSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        payload = make_vehicle_payload()
        complectations = payload['models'][0]['generations'][0]['complectations']
        rf_complectation = deepcopy(complectations[0])
        rf_complectation['name'] = '2.4 AT RF'
        rf_complectation['url'] = '/catalog/daewoo/alpheon/1002/'
        for spec in rf_complectation['specifications']['Основные параметры']:
            if spec['name'] == 'Марка кузова':
                spec['value'] = 'RF1'
        complectations.append(rf_complectation)

        with TemporaryDirectory() as directory:
            Path(directory, 'Daewoo.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            call_command('vehicle_load_from_json', directory, stdout=StringIO())

    def get_changelist(self, model, search_term: str):
        request = RequestFactory().get('/admin/', {SEARCH_VAR: search_term})
        request.user = AdminUser()
        return django_admin.site._registry[model].get_changelist_instance(request)

    def test_body_admin_regular_search_filters_by_body_code(self):
        """Проверяет поиск кузова в админке по частичному коду кузова."""

        changelist = self.get_changelist(Body, 'RF')

        self.assertEqual(set(changelist.queryset.values_list('code', flat=True)), {'RF1'})

    def test_modification_admin_regular_search_filters_by_body_code(self):
        """Проверяет поиск модификации в админке по коду связанного кузова."""

        changelist = self.get_changelist(Modification, 'RF')

        self.assertEqual(set(changelist.queryset.values_list('body__code', flat=True)), {'RF1'})


class VehicleAPITests(TestCase):
    def test_complectation_list_does_not_fetch_unrequested_specifications(self):
        modification = Modification.objects.first()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                '/api/vehicle/complectations',
                {'generation_id': modification.stage.generation_id, 'engine_id': modification.engine_id},
                secure=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()[0]['specifications'])
        selects = [
            query['sql']
            for query in queries
            if query['sql'].startswith('SELECT') and 'FROM "vehicle_complectation"' in query['sql']
        ]
        self.assertEqual(len(selects), 1)
        self.assertNotIn('"specifications"', selects[0])

    @classmethod
    def setUpTestData(cls):
        with TemporaryDirectory() as directory:
            Path(directory, 'Daewoo.json').write_text(
                json.dumps(make_vehicle_payload(), ensure_ascii=False),
                encoding='utf-8',
            )
            call_command('vehicle_load_from_json', directory, stdout=StringIO())

        cls.user = User.objects.create_user(
            username='vehicle-api',
            email='vehicle-api@example.com',
            phone='+79990000111',
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_vehicle_selection_flow(self):
        """Проверяет пользовательский flow выбора авто от марки до комплектации."""

        marks = self.client.get(path='/api/vehicle/marks', secure=True)
        self.assertEqual(marks.status_code, second=200)
        self.assertFalse(marks.json()[0]['is_domestic'])
        mark_id = marks.json()[0]['id']

        domestic_marks = self.client.get(path='/api/vehicle/marks', data={'is_domestic': 'true'}, secure=True)
        self.assertEqual(domestic_marks.status_code, second=200)
        self.assertEqual(domestic_marks.json(), second=[])

        models = self.client.get(path='/api/vehicle/models', data={'mark_id': mark_id}, secure=True)
        self.assertEqual(models.status_code, second=200)
        model_id = models.json()[0]['id']

        generations = self.client.get(path='/api/vehicle/generations', data={'model_id': model_id}, secure=True)
        self.assertEqual(generations.status_code, second=200)
        generation = generations.json()[0]
        self.assertEqual(generation['years'], second='2010 - 2015')

        bodies = self.client.get(path='/api/vehicle/bodies', data={'generation_id': generation['id']}, secure=True)
        self.assertEqual(bodies.status_code, second=200)
        self.assertTrue(bodies.json()[0]['is_any'])
        body_id = bodies.json()[1]['id']

        engines = self.client.get(
            path='/api/vehicle/engines',
            data={'generation_id': generation['id'], 'body_id': body_id},
            secure=True,
        )
        self.assertEqual(engines.status_code, second=200)
        engine_id = engines.json()[0]['engines'][0]['id']
        self.assertEqual(engines.json()[0]['label'], second='2.4 бензин')

        time.sleep(1.1)

        complectations = self.client.get(
            path='/api/vehicle/complectations',
            data={'generation_id': generation['id'], 'body_id': body_id, 'engine_id': engine_id},
            secure=True,
        )
        self.assertEqual(complectations.status_code, second=200)
        self.assertEqual(complectations.json()[0]['label'], second='2.4 AT CL240')
        self.assertIsNone(complectations.json()[0]['specifications'])

        complectations_with_specs = self.client.get(
            path='/api/vehicle/complectations',
            data={
                'generation_id': generation['id'],
                'body_id': body_id,
                'engine_id': engine_id,
                'include_specifications': 'true',
            },
            secure=True,
        )
        self.assertIn(member='Основные параметры', container=complectations_with_specs.json()[0]['specifications'])
