import json

from io import StringIO
from types import SimpleNamespace
from difflib import SequenceMatcher
from datetime import timedelta
from unittest.mock import patch, MagicMock

from django.db import connection
from django.test import TestCase, SimpleTestCase, override_settings
from django.utils import timezone
from django.test.utils import CaptureQueriesContext
from django.core.management import call_command

from catalog.etl import OpenAICatalogPartTypeClassificationETL
from core.models import User
from seller.models import Seller
from catalog.models import (
    Brand,
    Product,
    Category,
    PartType,
    CatalogPartTypeBatch,
    CatalogPartTypePrediction,
)
from catalog.classification import (
    TaxonomyIndex,
    _openai_client,
    apply_prediction,
    cancel_prediction,
    _collect_completed_batch,
    submit_catalog_part_type_batch,
    collect_catalog_part_type_batches,
)


class OpenAIProxyTests(SimpleTestCase):
    @override_settings(OPENAI_PROXY='socks5h://user:password@proxy.example:1080')
    @patch('catalog.classification.config', SimpleNamespace(OPENAI_KEY='test-key', OPENAI_URL='https://api.example/v1'))
    @patch('catalog.classification.DefaultHttpx2Client')
    @patch('catalog.classification.OpenAI')
    def test_client_uses_configured_proxy_without_environment_overrides(self, openai, http_client):
        self.assertIs(_openai_client(), openai.return_value)
        http_client.assert_called_once_with(proxy='socks5h://user:password@proxy.example:1080', trust_env=False)
        openai.assert_called_once_with(
            api_key='test-key',
            base_url='https://api.example/v1',
            timeout=180,
            max_retries=3,
            http_client=http_client.return_value,
        )

    @patch('catalog.classification.config', SimpleNamespace(OPENAI_KEY='test-key', OPENAI_URL='https://api.example/v1'))
    @patch('catalog.classification.OpenAI')
    def test_missing_proxy_prevents_direct_connection(self, openai):
        for proxy in (None, ''):
            with self.subTest(proxy=proxy), override_settings(OPENAI_PROXY=proxy):
                with self.assertRaisesMessage(ValueError, 'Настройте OPENAI_PROXY'):
                    _openai_client()
        openai.assert_not_called()


class CatalogClassificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user(
            username='classification',
            email='classification@example.com',
            phone='+79990000116',
        )
        cls.seller = Seller.objects.create(
            owner=user,
            name='Classification seller',
            slug='classification-seller',
            inn='5234567891',
            kpp='523456788',
            ogrn='5234567890124',
        )
        cls.brand = Brand.objects.create(name='Test brand', slug='test-brand')
        cls.service = Category.objects.filter(pk=1).first() or Category.add_root(pk=1, name='Служебная', slug='service')
        cls.service_type, _ = PartType.objects.get_or_create(
            pk=1, defaults={'category': cls.service, 'name': 'Служебный', 'slug': 'service'}
        )
        cls.category = Category.add_root(name='Фильтры', slug='filters')
        cls.part_type = PartType.objects.create(
            category=cls.category,
            name='Масляный фильтр',
            slug='oil-filter',
            aliases=['Фильтр масла'],
        )

    def product(self, sku, *, locked=False):
        return Product.objects.create(
            seller=self.seller,
            brand=self.brand,
            category=self.service,
            part_type=self.service_type,
            sku=sku,
            name='Фильтр масла',
            slug=f'filter-{sku.lower()}',
            classification_locked=locked,
        )

    def test_prediction_admin_export_is_available_without_import(self):
        from django.urls import reverse

        user = self.seller.owner
        user.is_staff = user.is_superuser = True
        user.save()
        self.client.force_login(user)
        response = self.client.get(reverse('admin:catalog_catalogparttypeprediction_export'), secure=True)
        self.assertEqual(response.status_code, 200)
        response = self.client.get(reverse('admin:catalog_catalogparttypeprediction_import'), secure=True)
        self.assertEqual(response.status_code, 403)

    def openai_client(self):
        client = MagicMock()
        client.files.create.return_value = SimpleNamespace(id='file-input')
        client.batches.create.return_value = SimpleNamespace(id='batch-test', status='validating')
        client.batches.retrieve.return_value = SimpleNamespace(
            status='completed',
            output_file_id='file-output',
            error_file_id=None,
            request_counts=SimpleNamespace(total=1, completed=1, failed=0),
        )
        content = json.dumps(
            {
                'results': [
                    {
                        'source_id': '0',
                        'decision': 'match',
                        'certainty': 'high',
                        'part_type_id': self.part_type.pk,
                        'reason': 'Совпадает',
                    }
                ]
            }
        )
        client.files.content.return_value = SimpleNamespace(
            text=json.dumps(
                {
                    'custom_id': 'catalog-0',
                    'response': {
                        'status_code': 200,
                        'body': {
                            'choices': [{'message': {'content': content}}],
                            'usage': {'prompt_tokens': 10, 'completion_tokens': 5},
                        },
                    },
                }
            )
        )
        return client

    def test_candidate_search_keeps_supplier_type_matches_with_noisy_product_name(self):
        lights = Category.add_root(name='Фары', slug='lights')
        headlight = PartType.objects.create(
            category=lights,
            name='Фара головного света',
            slug='headlight',
            aliases=['Блок-фара', 'Передняя фара'],
        )
        for index in range(25):
            PartType.objects.create(
                category=lights,
                name=f'Деталь фары {index}',
                slug=f'headlight-part-{index}',
            )

        candidates = TaxonomyIndex().find(
            'Фара Renault Megane 06-09 слева галоген с электрокорректором',
            'Фара',
        )

        self.assertIn(headlight.pk, [candidate.id for candidate in candidates])
        candidate = next(candidate for candidate in candidates if candidate.id == headlight.pk)
        self.assertEqual(candidate.path, 'Фары')

    def test_compound_name_matches_hub_and_coverage_agrees_with_search(self):
        category = Category.add_root(name='Подвеска', slug='hub-category')
        hub = PartType.objects.create(category=category, name='Ступица колеса', slug='hub')
        index = TaxonomyIndex()
        for text in ('Полуступица BMW X5 99-06', 'Полуступица', 'Ступица колеса'):
            with self.subTest(text=text):
                self.assertTrue(index.has_candidates(text))
                self.assertEqual(index.find(text)[0].id, hub.pk)
        self.assertFalse(index.has_candidates('XQZ991'))
        self.assertEqual(index.find('XQZ991'), [])

    @patch('catalog.classification._openai_client')
    def test_coverage_command_checks_products_without_writes_or_ai(self, openai_client):
        self.product('COVERED')
        unknown = self.product('UNKNOWN')
        Product.objects.filter(pk=unknown.pk).update(name='XQZ991')
        output = StringIO()
        with CaptureQueriesContext(connection) as queries:
            call_command('catalog_audit_classification_candidates', stdout=output)
        result = json.loads(output.getvalue())
        self.assertEqual(result['checked'], 2)
        self.assertEqual(result['without_candidates'], 1)
        self.assertEqual(result['examples'][0]['id'], unknown.pk)
        openai_client.assert_not_called()
        self.assertFalse(
            any(query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for query in queries)
        )

    def test_short_plural_and_yo_match_names_before_assignment_rules(self):
        category = Category.add_root(name='Освещение', slug='lamp-category')
        light = PartType.objects.create(category=category, name='Фары', slug='lights')
        PartType.objects.create(category=category, name='Крепление', slug='mount', assignment_rule='Фара')
        brush = PartType.objects.create(category=category, name='Щетка', slug='brush')
        index = TaxonomyIndex()
        self.assertEqual(index.find('Фара BMW')[0].id, light.pk)
        self.assertEqual(index.find('Щётка')[0].id, brush.pk)
        for text in ('Фара BMW', 'Щётка', 'XQZ991', ''):
            self.assertEqual(index.has_candidates(text), bool(index.find(text)))

    def test_candidate_search_matches_singular_and_plural_part_names(self):
        brakes = Category.add_root(name='Тормозная система', slug='brakes')
        disc = PartType.objects.create(
            category=brakes,
            name='Колодка дискового тормоза',
            slug='disc-brake-pad',
        )
        drum = PartType.objects.create(
            category=brakes,
            name='Колодка барабанного тормоза',
            slug='drum-brake-pad',
        )

        candidate_ids = [candidate.id for candidate in TaxonomyIndex().find('Колодки тормозные')]

        self.assertIn(disc.pk, candidate_ids)
        self.assertIn(drum.pk, candidate_ids)

    def test_candidate_search_skips_similarity_for_candidates_below_cutoff(self):
        for number in range(30):
            PartType.objects.create(
                category=self.category,
                name=f'Крепление {number}',
                slug=f'bracket-{number}',
                assignment_rule='Фильтр масла',
            )
        index = TaxonomyIndex()
        with patch('catalog.classification.SequenceMatcher', wraps=SequenceMatcher) as matcher:
            candidates = index.find('Фильтр масла', limit=1)
        self.assertEqual([candidate.id for candidate in candidates], [self.part_type.pk])
        self.assertEqual(matcher.call_count, len(index.candidates[self.part_type.pk].normalized_names))

    def test_candidate_search_keeps_all_ties_at_cutoff(self):
        for number in range(30):
            PartType.objects.create(
                category=self.category,
                name=f'Масло фильтр {number}',
                slug=f'filter-tie-{number}',
            )
        index = TaxonomyIndex()
        expected = sorted(
            index.candidates.values(),
            key=lambda candidate: (
                'фильтр масла' in candidate.normalized_names,
                len({'фильтр', 'фильт', 'масла', 'масл'} & index.name_keys[candidate.id]),
                len({'фильтр', 'масла'} & candidate.tokens) / 2,
                max(SequenceMatcher(None, 'фильтр масла', name).ratio() for name in candidate.normalized_names),
                candidate.id,
            ),
            reverse=True,
        )
        for limit in (0, 1, 5, 20, 100):
            with self.subTest(limit=limit):
                self.assertEqual(index.find('Фильтр масла', limit=limit), expected[:limit])

    @patch('catalog.classification._openai_client')
    def test_cached_prediction_does_not_repeat_candidate_search(self, openai_client):
        self.product('CACHE-FIRST')
        openai_client.return_value = self.openai_client()
        submit_catalog_part_type_batch()
        collect_catalog_part_type_batches()
        second = self.product('CACHE-SECOND')
        with patch.object(TaxonomyIndex, 'find', side_effect=AssertionError('Cached group was ranked again')):
            stats = submit_catalog_part_type_batch(auto_apply=True)
        self.assertEqual(stats['cached'], 1)
        second.refresh_from_db()
        self.assertEqual(second.part_type_id, self.part_type.pk)

    @patch('catalog.classification._openai_client')
    def test_etl_persists_progress_before_upload_and_counts_products(self, openai_client):
        self.product('PROGRESS-1')
        self.product('PROGRESS-2')
        wrapper = OpenAICatalogPartTypeClassificationETL()
        client = self.openai_client()
        openai_client.return_value = client

        def upload(**kwargs):
            wrapper.current_step.refresh_from_db()
            self.assertIn('Подготовлено групп: 1/1', wrapper.current_step.log)
            self.assertIn('Отправка JSONL в OpenAI', wrapper.current_step.log)
            return SimpleNamespace(id='file-input')

        client.files.create.side_effect = upload
        limit_field = next(parameter for parameter in wrapper.input_parameters if parameter.name == 'limit')
        wrapper.start(limit=limit_field.get_form_field().clean(100_000))
        wrapper.current_step.refresh_from_db()
        self.assertEqual(wrapper.current_step.processed_count, 2)
        self.assertEqual(wrapper.current_step.status, 'success')

    @patch('catalog.classification._openai_client')
    def test_groups_equivalent_products_and_applies_only_unlocked_service_products(self, openai_client):
        first = self.product('FILTER-1')
        second = self.product('FILTER-2')
        locked = self.product('FILTER-3', locked=True)
        openai_client.return_value = self.openai_client()

        stats = submit_catalog_part_type_batch(limit=10, auto_apply=True)
        self.assertEqual(stats['products'], 2)
        self.assertEqual(stats['api_requests'], 1)
        self.assertFalse(CatalogPartTypePrediction.objects.exists())
        result = collect_catalog_part_type_batches()

        first.refresh_from_db()
        second.refresh_from_db()
        locked.refresh_from_db()
        self.assertEqual(result['applied'], 2)
        self.assertEqual(first.part_type, self.part_type)
        self.assertEqual(second.category, self.category)
        self.assertTrue(first.classification_locked)
        self.assertEqual(first.classification_source, 'ai')
        self.assertEqual(locked.part_type, self.service_type)
        self.assertEqual(CatalogPartTypePrediction.objects.count(), 2)
        self.assertEqual(CatalogPartTypeBatch.objects.get().status, 'completed')

        self.assertTrue(cancel_prediction(CatalogPartTypePrediction.objects.get(product=first)))
        Product.objects.filter(pk=second.pk).update(classification_source='manual')
        self.assertFalse(cancel_prediction(CatalogPartTypePrediction.objects.get(product=second)))
        second.refresh_from_db()
        self.assertEqual(second.part_type, self.part_type)

    @patch('catalog.classification._openai_client')
    def test_shadow_mode_leaves_product_in_service_and_does_not_repeat_it(self, openai_client):
        product = self.product('FILTER-1')
        openai_client.return_value = self.openai_client()

        submit_catalog_part_type_batch(limit=10, auto_apply=False)
        collect_catalog_part_type_batches()
        product.refresh_from_db()
        self.assertEqual(product.part_type, self.service_type)
        self.assertEqual(CatalogPartTypePrediction.objects.get(product=product).status, 'suggested')
        self.assertEqual(submit_catalog_part_type_batch(limit=10)['products'], 0)

        prediction = CatalogPartTypePrediction.objects.get(product=product)
        self.assertTrue(apply_prediction(prediction))
        product.refresh_from_db()
        prediction.refresh_from_db()
        self.assertEqual(product.part_type, self.part_type)
        self.assertTrue(product.classification_locked)
        self.assertEqual(product.classification_source, 'review')
        self.assertEqual(prediction.status, 'applied')

        self.assertTrue(cancel_prediction(prediction))
        self.assertFalse(cancel_prediction(prediction))
        product.refresh_from_db()
        prediction.refresh_from_db()
        self.assertEqual((product.part_type_id, product.category_id), (1, 1))
        self.assertEqual(product.classification_source, 'service')
        self.assertFalse(product.classification_locked)
        self.assertEqual(prediction.status, 'cancelled')
        self.assertEqual(submit_catalog_part_type_batch(limit=10, auto_apply=True)['products'], 0)
        self.assertTrue(apply_prediction(prediction))

    @patch('catalog.classification._openai_client')
    def test_invalid_ai_candidate_is_retryable(self, openai_client):
        self.product('FILTER-1')
        client = self.openai_client()
        output = json.loads(client.files.content.return_value.text)
        content = json.loads(output['response']['body']['choices'][0]['message']['content'])
        content['results'][0]['part_type_id'] = 999999
        output['response']['body']['choices'][0]['message']['content'] = json.dumps(content)
        client.files.content.return_value.text = json.dumps(output)
        openai_client.return_value = client

        submit_catalog_part_type_batch(limit=10)
        self.assertEqual(collect_catalog_part_type_batches()['errors'], 1)
        prediction = CatalogPartTypePrediction.objects.get()
        self.assertEqual(prediction.status, 'error')
        self.assertEqual(prediction.attempt_count, 1)
        self.assertGreater(prediction.next_retry_at, timezone.now())
        client.batches.create.return_value.id = 'batch-retry'
        self.assertEqual(submit_catalog_part_type_batch(limit=10)['products'], 0)
        CatalogPartTypePrediction.objects.update(next_retry_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(submit_catalog_part_type_batch(limit=10)['products'], 1)

    @patch('catalog.classification._openai_client')
    def test_bad_candidate_retries_only_its_group(self, openai_client):
        first = self.product('FILTER-1')
        second = self.product('FILTER-2')
        second.name = 'Фильтр масла другой'
        second.save(update_fields=['name'])
        client = self.openai_client()
        output = json.loads(client.files.content.return_value.text)
        content = json.loads(output['response']['body']['choices'][0]['message']['content'])
        content['results'].append({**content['results'][0], 'source_id': '1'})
        content['results'][0]['part_type_id'] = 999999
        output['response']['body']['choices'][0]['message']['content'] = json.dumps(content)
        client.files.content.return_value.text = json.dumps(output)
        openai_client.return_value = client

        submit_catalog_part_type_batch(limit=10, auto_apply=True)
        result = collect_catalog_part_type_batches()

        self.assertEqual((result['errors'], result['applied']), (1, 1))
        failed = CatalogPartTypePrediction.objects.get(product=first)
        self.assertEqual(failed.status, 'error')
        self.assertIn('999999', failed.reason)
        self.assertGreater(failed.next_retry_at, timezone.now())
        self.assertEqual(CatalogPartTypePrediction.objects.get(product=second).status, 'applied')
        second.refresh_from_db()
        self.assertEqual(second.part_type_id, self.part_type.pk)

    @patch('catalog.classification._openai_client')
    def test_expired_batch_keeps_partial_success_and_retries_missing_response(self, openai_client):
        first = self.product('FILTER-1')
        second = self.product('FILTER-2')
        second.name = 'Фильтр масла другой'
        second.save(update_fields=['name'])
        client = self.openai_client()
        client.batches.retrieve.return_value.status = 'expired'
        client.batches.retrieve.return_value.request_counts = SimpleNamespace(total=2, completed=1, failed=1)
        openai_client.return_value = client

        submit_catalog_part_type_batch(limit=10, request_batch_size=1, auto_apply=True)
        result = collect_catalog_part_type_batches()

        self.assertEqual(result['applied'], 1)
        self.assertEqual(result['errors'], 1)
        self.assertEqual(CatalogPartTypeBatch.objects.get().status, 'expired')
        self.assertEqual(CatalogPartTypePrediction.objects.get(product=first).status, 'applied')
        self.assertEqual(CatalogPartTypePrediction.objects.get(product=second).status, 'error')

    @patch('catalog.classification._source_type_names')
    @patch('catalog.classification._openai_client')
    def test_supplier_original_type_is_used_for_candidates(self, openai_client, source_type_names):
        product = self.product('FILTER-1')
        product.name = 'Неизвестная деталь'
        product.save(update_fields=['name'])
        source_type_names.return_value = {product.pk: 'Масляный фильтр'}
        client = self.openai_client()
        openai_client.return_value = client

        self.assertEqual(submit_catalog_part_type_batch(limit=10)['api_requests'], 1)
        self.assertIn('Масляный фильтр', client.files.create.call_args.kwargs['file'][1].decode())

    @patch('catalog.classification._openai_client')
    def test_no_candidate_is_rechecked_when_taxonomy_changes(self, openai_client):
        product = self.product('FILTER-1')
        product.name = 'Ступица колеса'
        product.save(update_fields=['name'])
        openai_client.return_value = self.openai_client()

        self.assertEqual(submit_catalog_part_type_batch(limit=10)['api_requests'], 0)
        self.assertEqual(CatalogPartTypePrediction.objects.get(product=product).status, 'review')
        self.assertEqual(submit_catalog_part_type_batch(limit=10)['products'], 0)
        PartType.objects.create(category=self.category, name='Ступица колеса', slug='hub')
        self.assertEqual(submit_catalog_part_type_batch(limit=10)['api_requests'], 1)

    @patch('catalog.classification._openai_client')
    def test_manual_prediction_is_not_replaced_after_product_change(self, openai_client):
        product = self.product('FILTER-1')
        openai_client.return_value = self.openai_client()
        submit_catalog_part_type_batch(limit=10)
        collect_catalog_part_type_batches()
        prediction = CatalogPartTypePrediction.objects.get(product=product)
        prediction.manual_override = True
        prediction.save(update_fields=['manual_override'])
        product.name = 'Фильтр масла новый'
        product.save(update_fields=['name'])

        self.assertEqual(submit_catalog_part_type_batch(limit=10)['products'], 0)
        prediction.refresh_from_db()
        self.assertTrue(prediction.manual_override)

    @patch('catalog.classification._openai_client')
    def test_collecting_same_batch_twice_does_not_repeat_attempt(self, openai_client):
        product = self.product('FILTER-1')
        client = self.openai_client()
        openai_client.return_value = client
        submit_catalog_part_type_batch(limit=10)
        batch = CatalogPartTypeBatch.objects.get()
        batch.output_file_id = 'file-output'
        batch.save(update_fields=['output_file_id'])

        self.assertEqual(_collect_completed_batch(client, batch, TaxonomyIndex())['applied'], 0)
        self.assertEqual(_collect_completed_batch(client, batch, TaxonomyIndex())['applied'], 0)
        self.assertEqual(CatalogPartTypePrediction.objects.get(product=product).attempt_count, 1)

    @patch('catalog.classification.MAX_BATCH_REQUESTS', 1)
    @patch('catalog.classification._openai_client')
    def test_one_run_submits_and_collects_multiple_batches(self, openai_client):
        first = self.product('FILTER-1')
        second = self.product('FILTER-2')
        second.name = 'Фильтр масла другой'
        second.save(update_fields=['name'])
        client = self.openai_client()
        client.batches.create.side_effect = [
            SimpleNamespace(id='batch-first', status='validating'),
            SimpleNamespace(id='batch-second', status='validating'),
        ]
        openai_client.return_value = client

        stats = submit_catalog_part_type_batch(limit=10, request_batch_size=1)
        self.assertEqual(stats['api_requests'], 2)
        self.assertEqual(stats['submitted_products'], 2)
        self.assertEqual(stats['openai_batch_ids'], ['batch-first', 'batch-second'])
        self.assertEqual(client.files.create.call_count, 2)
        batches = list(CatalogPartTypeBatch.objects.order_by('pk'))
        self.assertEqual(stats['batch_ids'], [batch.pk for batch in batches])
        self.assertEqual([batch.request_count for batch in batches], [1, 1])
        submitted = {
            product_id
            for batch in batches
            for groups in batch.request_data.values()
            for group in groups
            for product_id in group['product_ids']
        }
        self.assertEqual(submitted, {first.pk, second.pk})
        with self.assertRaisesMessage(ValueError, 'Уже есть незавершённый OpenAI batch'):
            submit_catalog_part_type_batch()

        output = client.files.content.return_value.text
        client.files.content.side_effect = [
            SimpleNamespace(text=output),
            SimpleNamespace(text=output.replace('catalog-0', 'catalog-1')),
        ]
        self.assertEqual(collect_catalog_part_type_batches()['completed'], 2)
        self.assertEqual(CatalogPartTypePrediction.objects.filter(product_id__in=submitted).count(), 2)
        self.assertEqual(submit_catalog_part_type_batch()['products'], 0)

    @patch('catalog.classification._openai_client')
    def test_failure_uploading_later_batch_keeps_first_batch_collectable(self, openai_client):
        self.product('FILTER-1')
        second = self.product('FILTER-2')
        second.name = 'Фильтр масла другой'
        second.save(update_fields=['name'])
        client = self.openai_client()
        client.files.create.side_effect = [SimpleNamespace(id='file-first'), SimpleNamespace(id='file-second')]
        client.batches.create.side_effect = [client.batches.create.return_value, RuntimeError('submit failed')]
        openai_client.return_value = client

        with self.assertRaisesMessage(RuntimeError, 'submit failed'):
            submit_catalog_part_type_batch(request_batch_size=1, requests_per_batch=1)

        self.assertEqual(CatalogPartTypeBatch.objects.get().input_file_id, 'file-first')
        client.files.delete.assert_called_once_with('file-second')
        self.assertEqual(collect_catalog_part_type_batches()['completed'], 1)
