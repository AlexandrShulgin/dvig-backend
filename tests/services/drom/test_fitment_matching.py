import json

from io import StringIO
from unittest.mock import call, patch

from django.test import TestCase
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError

from seller.models import Seller
from catalog.models import Brand, Product, Category, PartType, ProductVehicleFitment, ProductVehicleFitmentSource
from vehicle.models import Body, Mark, Model, Engine, Region, BodyType, Generation, Modification, GenerationStage
from services.drom.fitment_client import DromFitmentError
from services.drom.fitment_matching import match_variations


class TerminalOutput(StringIO):
    def isatty(self):
        return True


class DromFitmentMatchingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        mark = Mark.objects.create(name='Subaru', slug='subaru')
        model = Model.objects.create(mark=mark, name='XV', slug='xv')
        cls.generation = Generation.objects.create(model=model, name='2', slug='2', number=2)
        region = Region.objects.create(code='jp', name='Япония')
        stage = GenerationStage.objects.create(generation=cls.generation, region=region, from_year=2017, to_year=2020)
        GenerationStage.objects.create(
            generation=cls.generation, region=region, from_year=2020, restyling_number=1, is_restyling=True
        )
        body_type = BodyType.objects.create(name='Хэтчбек')
        cls.body = Body.objects.create(generation=cls.generation, body_type=body_type, code='GT7', slug='gt7')
        cls.engine = Engine.objects.create(code='FB20', slug='fb20')
        Modification.objects.create(stage=stage, body=cls.body, engine=cls.engine)

        owner = get_user_model().objects.create_user(
            username='drom-fitment', email='drom-fitment@example.com', phone='+79990000153'
        )
        cls.seller = Seller.objects.create(owner=owner, name='Drom fitment', slug='drom-fitment', inn='1234567891')
        cls.brand = Brand.objects.create(name='SAT', slug='sat')
        cls.category = Category.add_root(name='Запчасти', slug='parts')
        cls.part_type = PartType.objects.create(name='Запчасть', slug='part', category=cls.category)

    @classmethod
    def create_product(cls, sku, slug, *, with_brand=True):
        return Product.objects.create(
            seller=cls.seller,
            brand=cls.brand if with_brand else None,
            category=cls.category,
            part_type=cls.part_type,
            sku=sku,
            name='Запчасть',
            slug=slug,
        )

    def test_matches_body_and_engine_independently_and_keeps_partial_stage_for_review(self):
        model = {'firm': 'Subaru', 'model': 'XV'}
        stage = {**model, 'generation': '2.0'}
        matched, review = match_variations([stage, {**model, 'body': 'GT7'}, {**model, 'engine': 'FB20'}])
        self.assertEqual(
            matched,
            [
                {'generation_id': self.generation.pk, 'body_id': self.body.pk},
                {'generation_id': self.generation.pk, 'engine_id': self.engine.pk},
            ],
        )
        self.assertEqual(review, [{'variation': stage, 'candidate_count': 0}])

    def test_matches_engine_codes_regardless_of_hyphen_or_case(self):
        model = {'firm': 'Subaru', 'model': 'XV'}
        engine = Engine.objects.create(code='1MZ-FE', slug='1mz-fe')
        stage = self.generation.stages.get(restyling_number=0)
        Modification.objects.create(stage=stage, body=self.body, engine=engine)

        matched, review = match_variations([{**model, 'engine': '1mzfe'}, {**model, 'engine': 'FB-20'}])

        self.assertEqual(
            matched,
            [
                {'generation_id': self.generation.pk, 'engine_id': engine.pk},
                {'generation_id': self.generation.pk, 'engine_id': self.engine.pk},
            ],
        )
        self.assertEqual(review, [])

    def test_engine_match_without_hyphen_still_requires_a_unique_generation(self):
        stage = self.generation.stages.get(restyling_number=0)
        generation = Generation.objects.create(model=self.generation.model, name='3', slug='3', number=3)
        other_stage = GenerationStage.objects.create(generation=generation, region=stage.region, from_year=2023)
        body = Body.objects.create(generation=generation, body_type=self.body.body_type, code='GU7', slug='gu7')
        Modification.objects.create(stage=other_stage, body=body, engine=self.engine)
        variation = {'firm': 'Subaru', 'model': 'XV', 'engine': 'FB-20'}

        matched, review = match_variations([variation])

        self.assertEqual(matched, [])
        self.assertEqual(review, [{'variation': variation, 'candidate_count': 2}])

    def test_matches_generation_only_when_all_stages_are_returned(self):
        model = {'firm': 'Subaru', 'model': 'XV'}
        matched, review = match_variations([{**model, 'generation': '2.0'}, {**model, 'generation': '2.1'}])
        self.assertEqual(matched, [{'generation_id': self.generation.pk}])
        self.assertEqual(review, [])

    def test_command_applies_drom_sources_without_duplicating_manual_fitment(self):
        product = self.create_product('ST-47-0037', 'drom-part')
        manual = ProductVehicleFitment.objects.create(product=product, generation=self.generation)
        variation = {'firm': 'Subaru', 'model': 'XV', 'body': 'GT7'}
        command_module = 'services.drom.management.commands.drom_fitments'

        with (
            patch(f'{command_module}.open_adding_form'),
            patch(f'{command_module}.fetch_variations', return_value=(1, [variation])),
        ):
            out = StringIO()
            log = StringIO()
            call_command('drom_fitments', str(product.pk), stdout=out, stderr=log)
            self.assertEqual(json.loads(out.getvalue())['status'], 'matched')
            self.assertEqual(log.getvalue(), f'Запчасть №{product.pk} - SAT ST-47-0037 - нашли 1 применимость\n')
            self.assertEqual(ProductVehicleFitmentSource.objects.count(), 0)

            for _ in range(2):
                call_command('drom_fitments', str(product.pk), '--apply', stdout=StringIO(), stderr=StringIO())

        manual.refresh_from_db()
        self.assertFalse(manual.managed_by_supplier)
        self.assertEqual(product.vehicle_fitments.count(), 2)
        source = ProductVehicleFitmentSource.objects.get(source='drom', source_id=str(product.pk))
        self.assertEqual(source.fitment.body_id, self.body.pk)

    def test_command_catalog_resumes_after_last_success_and_skips_products_without_lookup_fields(self):
        first = self.create_product('ST-47-0037', 'first')
        self.create_product('ST-47-0001', 'no-brand', with_brand=False)
        self.create_product('   ', 'blank-article')
        second = self.create_product('ST-47-0009', 'second')
        third = self.create_product('ST-47-0010', 'third')
        command_module = 'services.drom.management.commands.drom_fitments'
        out = StringIO()

        with (
            patch(f'{command_module}.open_adding_form'),
            patch(f'{command_module}.fetch_variations') as fetch,
            patch(f'{command_module}.time.sleep') as sleep,
            patch.dict('os.environ', {'DROM_FITMENT_DELAY_SECONDS': '5'}),
        ):
            fetch.side_effect = [(1, []), DromFitmentError('Дром вернул HTTP 403')]
            log = StringIO()
            with self.assertRaisesMessage(CommandError, 'Дром вернул HTTP 403'):
                call_command('drom_fitments', '--all', stdout=out, stderr=log)
            self.assertIn(f'Запчасть №{second.pk} - SAT ST-47-0009 - ошибка: Дром вернул HTTP 403', log.getvalue())
            rows = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual(
                [(row['product_id'], row['status']) for row in rows],
                [(first.pk, 'empty'), (second.pk, 'error')],
            )

            fetch.side_effect = [(2, []), (2, [])]
            out = StringIO()
            terminal = TerminalOutput()
            call_command('drom_fitments', '--all', '--after-id', str(first.pk), stdout=out, stderr=terminal)
            self.assertIn('2/2', terminal.getvalue())
            self.assertIn(f'Запчасть №{third.pk} - SAT ST-47-0010 - нашли 0 применимостей', terminal.getvalue())

        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([row['product_id'] for row in rows], [second.pk, third.pk])
        self.assertEqual(sleep.call_args_list, [call(5), call(5)])
