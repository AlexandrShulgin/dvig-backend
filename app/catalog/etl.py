from django import forms

from etl.wrapper import flow, ETLWrapper, ETLParameter
from etl.registry import register_etl
from catalog.classification import MAX_BATCH_REQUESTS, DEFAULT_REQUESTS_PER_BATCH, submit_catalog_part_type_batch


@register_etl
class OpenAICatalogPartTypeClassificationETL(ETLWrapper):
    """Классификация товаров каталога через OpenAI Batch API"""

    concurrency_key = 'catalog:openai-part-type-classification'
    concurrency_timeout = 60 * 60 * 24
    input_parameters = (
        ETLParameter(
            name='limit',
            field_class=forms.IntegerField,
            label='Максимум товаров',
            initial=1000,
            help_text='Товары автоматически разбиваются на несколько пакетов OpenAI.',
            field_kwargs={'min_value': 1, 'max_value': 100_000},
        ),
        ETLParameter(
            name='request_batch_size',
            field_class=forms.IntegerField,
            label='Позиций в одном запросе',
            initial=10,
            field_kwargs={'min_value': 1, 'max_value': 25},
        ),
        ETLParameter(
            name='requests_per_batch',
            field_class=forms.IntegerField,
            label='Максимум запросов в одном пакете',
            initial=DEFAULT_REQUESTS_PER_BATCH,
            help_text='JSONL также автоматически делится при достижении лимита размера файла.',
            field_kwargs={'min_value': 1, 'max_value': MAX_BATCH_REQUESTS},
        ),
        ETLParameter(
            name='auto_apply',
            field_class=forms.BooleanField,
            label='Применить предложения с высокой уверенностью',
            help_text='Изменяет только товары в служебной категории без ручной блокировки.',
            field_kwargs={'required': False},
        ),
    )

    def start(
        self,
        *,
        limit: int = 1000,
        request_batch_size: int = 10,
        requests_per_batch: int = DEFAULT_REQUESTS_PER_BATCH,
        auto_apply: bool = False,
    ):
        self.limit = limit
        self.request_batch_size = request_batch_size
        self.requests_per_batch = requests_per_batch
        self.auto_apply = auto_apply
        return self.run()

    @flow(step=1)
    def flow_classify(self, items):
        """Подбор кандидатов и отправка JSONL-пакетов в OpenAI"""

        stats = submit_catalog_part_type_batch(
            limit=self.limit,
            request_batch_size=self.request_batch_size,
            requests_per_batch=self.requests_per_batch,
            auto_apply=self.auto_apply,
            report_progress=self._report_progress,
        )
        self.current_step.update_processed_count(stats['products'])
        self.logger.info('Пакеты AI-классификации каталога: %s', stats)
        return stats

    def _report_progress(self, message: str):
        self._raise_if_cancelled()
        self.logger.info(message)
        self._flush_log_buffer()
