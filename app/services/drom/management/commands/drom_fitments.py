import json
import math
import time

from os import environ
from uuid import uuid4
from pathlib import Path
from http.cookies import CookieError, SimpleCookie
from collections.abc import Iterable, Iterator

from django.db.models import Max, QuerySet
from django.core.management.base import BaseCommand, CommandError

import httpx

from tqdm import tqdm

from catalog.models import Product
from catalog.fitments import publish_supplier_fitments
from services.drom.fitment_client import (
    BASE_URL,
    DromFitmentError,
    fetch_variations,
    open_adding_form,
    parse_variations,
    validate_draft_url,
)
from services.drom.fitment_matching import match_variations


DROM_FITMENT_DELAY_SECONDS = 1


class Command(BaseCommand):
    help = 'Проверяет применимость Дрома для указанных товаров и формирует отчёт JSON Lines'

    def add_arguments(self, parser):
        parser.add_argument('product_ids', metavar='PRODUCT_ID', type=int, nargs='*')
        parser.add_argument('--all', action='store_true', help='Обработать весь каталог по ID товара')
        parser.add_argument('--after-id', type=int, help='В режиме --all продолжить со следующего ID')
        source = parser.add_mutually_exclusive_group()
        source.add_argument('--response-file', type=Path, help='Сохранённый JSON расчёта для одного товара')
        source.add_argument('--draft-id', type=int, help='ID отдельного черновика в уже открытой сессии Дрома')
        parser.add_argument('--city', type=int, default=76, help='Город формы Дрома (по умолчанию 76)')
        parser.add_argument('--apply', action='store_true', help='Записать однозначные совпадения из ответа Дрома')

    def handle(self, *args, **options):
        """Выбирает товары и запускает расчёт или разбор сохранённого ответа"""

        product_ids = list(dict.fromkeys(options['product_ids']))
        response_file = options['response_file']
        after_id = options['after_id']
        if options['all']:
            if product_ids or response_file:
                raise CommandError('--all нельзя сочетать с ID товаров или --response-file')
            if after_id is not None and after_id < 0:
                raise CommandError('--after-id должен быть неотрицательным числом')
            catalog = self._catalog_products(after_id or 0)
            products, total = self._iter_catalog_products(catalog, after_id or 0), catalog.count()
        else:
            if not product_ids or after_id is not None:
                raise CommandError('Укажите ID товаров или --all. Параметр --after-id используется с --all')
            products = self._selected_products(product_ids)
            total = len(products)
        try:
            if response_file:
                if len(product_ids) != 1 or options['apply']:
                    raise CommandError('Файл ответа используется для одного товара в режиме отчёта')
                saved = parse_variations(json.loads(response_file.read_text(encoding='utf-8-sig')))
                self._report(products[0], saved, apply=False)
                return
            self._run_live(products, options['draft_id'], options['city'], total=total, apply=options['apply'])
        except (OSError, ValueError, DromFitmentError) as exc:
            raise CommandError(str(exc)) from exc

    @staticmethod
    def _selected_products(product_ids: list[int]) -> list[Product]:
        products = Product.objects.select_related('brand').in_bulk(product_ids)
        if any(pk not in products or not products[pk].brand or not products[pk].sku.strip() for pk in product_ids):
            raise CommandError('Для каждого ID нужен существующий товар с производителем и артикулом')
        return [products[pk] for pk in product_ids]

    @staticmethod
    def _catalog_products(after_id: int) -> QuerySet[Product]:
        last_id = Product.objects.aggregate(last_id=Max('pk'))['last_id'] or 0
        return (
            Product.objects.filter(pk__gt=after_id, pk__lte=last_id, sku__regex=r'\S', brand__name__regex=r'\S')
            .select_related('brand')
            .order_by('pk')
        )

    @staticmethod
    def _iter_catalog_products(products: QuerySet[Product], after_id: int) -> Iterator[Product]:
        while batch := list(products.filter(pk__gt=after_id)[:500]):
            yield from batch
            after_id = batch[-1].pk

    def _run_live(self, products: Iterable[Product], draft_id: int | None, city: int, *, total: int, apply: bool):
        if city < 1 or (draft_id is not None and draft_id < 1):
            raise CommandError('ID города и черновика должны быть положительными числами')
        adding_uid, cookies = self._draft_session(draft_id, city)
        form_url = validate_draft_url(environ.get('DROM_FITMENT_FORM_URL', f'{BASE_URL}/adding?type=goods&city={city}'))
        try:
            delay = float(DROM_FITMENT_DELAY_SECONDS)
        except ValueError as exc:
            raise CommandError('DROM_FITMENT_DELAY_SECONDS должна быть числом') from exc
        if not math.isfinite(delay) or delay < 0:
            raise CommandError('DROM_FITMENT_DELAY_SECONDS должна быть конечным неотрицательным числом')

        headers = {
            'Accept': '*/*',
            'Accept-Language': 'ru,en;q=0.9',
            'Origin': BASE_URL,
            'Referer': form_url,
            'X-Requested-With': 'XMLHttpRequest',
        }
        # Django OutputWrapper добавляет перенос строки к обновлениям шкалы tqdm.
        with (
            httpx.Client(base_url=BASE_URL, headers=headers, cookies=cookies, timeout=20, trust_env=False) as client,
            tqdm(
                products, total=total, desc='Применимость Дрома', unit='запч.', file=self.stderr._out, disable=None
            ) as progress,
        ):
            for index, product in enumerate(progress):
                if index:
                    time.sleep(delay)
                try:
                    if index == 0 and draft_id is None:
                        open_adding_form(client, form_url)
                    draft_id, variations = fetch_variations(
                        client, draft_id=draft_id, adding_uid=adding_uid, brand=product.brand.name, article=product.sku
                    )
                except DromFitmentError as exc:
                    self._emit(product, 'error', error=str(exc))
                    raise
                self._report(product, variations, apply=apply)

    @staticmethod
    def _draft_session(draft_id: int | None, city: int) -> tuple[str, httpx.Cookies]:
        cookies = httpx.Cookies()
        cookies.set('city', str(city), domain='baza.drom.ru', path='/')
        if draft_id is None:
            return uuid4().hex[:8], cookies

        adding_uid = environ.get('DROM_FITMENT_ADDING_UID', '').strip()
        try:
            cookie = SimpleCookie(environ.get('DROM_FITMENT_COOKIE', ''))
        except CookieError:
            raise CommandError('DROM_FITMENT_COOKIE имеет неверный формат') from None
        if not adding_uid or not cookie:
            raise CommandError('Укажите DROM_FITMENT_ADDING_UID и DROM_FITMENT_COOKIE сессии черновика')
        for name, value in cookie.items():
            cookies.set(name, value.value, domain='baza.drom.ru', path='/')
        return adding_uid, cookies

    def _report(self, product, variations: list[dict], *, apply: bool):
        candidates, review = match_variations(variations)
        status = 'review' if review else 'matched' if candidates else 'empty'
        result = {'matched': candidates, 'review': review, 'variations': variations}
        if apply:
            result['applied'] = publish_supplier_fitments(
                product=product, source='drom', source_id=str(product.pk), candidates=candidates
            )
        self._emit(product, status, **result)

    def _emit(self, product, status: str, **result):
        self.stdout.write(
            json.dumps(
                {
                    'product_id': product.pk,
                    'brand': product.brand.name,
                    'article': product.sku,
                    'status': status,
                    **result,
                },
                ensure_ascii=False,
            )
        )
        self.stdout.flush()
        if status == 'error':
            message = f'ошибка: {result["error"]}'
        else:
            count = len(result['variations'])
            noun = 'применимостей'
            if not 11 <= count % 100 <= 14:
                if count % 10 == 1:
                    noun = 'применимость'
                elif count % 10 in (2, 3, 4):
                    noun = 'применимости'
            message = f'нашли {count} {noun}'
            if result['review']:
                message += f' (сопоставлено: {len(result["matched"])}, на проверку: {len(result["review"])})'
        prefix = f'Запчасть №{product.pk} - {product.brand.name} {product.sku}'
        tqdm.write(f'{prefix} - {message}', file=self.stderr._out)
        self.stderr.flush()
