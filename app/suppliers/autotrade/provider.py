"""Провайдер заказов AutoTrade.

Оформление через `createDocRealization` с `from_basket=2` - заказ одним
вызовом без серверной корзины, что избавляет от хрупкой последовательности
«очистить → наполнить → оформить». Вызов сериализуется через
`supplier_rate_limit` (scope `order`), чтобы два процесса не оформляли
заказы одновременно.
"""

import logging

from constance import config

from suppliers.base import (
    BaseSupplierProvider,
    SupplierProviderError,
    SupplierOrderPlacement,
)
from suppliers.common.client import supplier_rate_limit

from .client import AutoTradeClient, AutoTradeAPIError
from .models import ATWarehouse


logger = logging.getLogger(__name__)


class AutoTradeSupplierProvider(BaseSupplierProvider):
    """Заказы у AutoTrade через JSON API"""

    @property
    def is_configured(self) -> bool:
        return bool(config.AUTOTRADE_API_TOKEN)

    def _resolve_external_warehouse_id(self, item) -> int:
        """Возвращает id склада AutoTrade для позиции заказа поставщику"""

        if item.external_warehouse_id:
            return int(item.external_warehouse_id)

        if item.order_item_id and item.order_item.warehouse_id:
            at_warehouse = ATWarehouse.objects.filter(warehouse_id=item.order_item.warehouse_id).first()
            if at_warehouse:
                return at_warehouse.pk

        raise SupplierProviderError(
            f'Для позиции «{item.article}» не удалось определить склад AutoTrade '
            f'(заполни external_warehouse_id или привяжи позицию к виртуальному складу)'
        )

    def create_order(self, supplier_order) -> SupplierOrderPlacement:
        items = list(supplier_order.items.select_related('order_item', 'order_item__warehouse'))
        if not items:
            raise SupplierProviderError('Заказ поставщику не содержит позиций')

        payload_items = []
        for item in items:
            if not item.brand_name:
                raise SupplierProviderError(f'Для позиции «{item.article}» не указан бренд')
            payload_items.append(
                {
                    'article': item.article,
                    'brand': item.brand_name,
                    'amount': item.quantity,
                    'id_group_stocks': self._resolve_external_warehouse_id(item),
                    'comment': f'Заказ DVIG #{supplier_order.order.number}' if supplier_order.order_id else '',
                }
            )

        request_params: dict = {'items': payload_items, 'from_basket': 2}
        if supplier_order.contract_id:
            request_params['contract_id'] = supplier_order.contract_id
        if supplier_order.comment:
            request_params['comment'] = supplier_order.comment

        # Лимит 1 rps на корзину/заказы не действует, но оформление сериализуем
        with (
            supplier_rate_limit(self.code, min_interval=0, scope='order'),
            AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client,
        ):
            try:
                response = client.createDocRealization(**request_params)
            except AutoTradeAPIError as error:
                raise SupplierProviderError(f'AutoTrade отклонил заказ: {error}') from error
            except Exception as error:
                raise SupplierProviderError(f'Ошибка вызова AutoTrade API: {error}') from error

        response_data = response if isinstance(response, dict) else {'raw': response}
        order_numbers = response_data.get('order_numbers') or {}
        if not order_numbers:
            raise SupplierProviderError(f'AutoTrade не вернул номера заказов: {response_data}')

        external_id = ', '.join(str(number) for number in order_numbers.values())
        logger.info(
            'AutoTrade order placed for SupplierOrder %s: %s',
            supplier_order.pk,
            external_id,
        )

        return SupplierOrderPlacement(external_id=external_id, raw_response=response_data)

    def get_order_status(self, external_id: str) -> dict:
        with (
            supplier_rate_limit(self.code, min_interval=0, scope='order'),
            AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client,
        ):
            try:
                return client.getOrdersItems(orders=[external_id])
            except Exception as error:
                raise SupplierProviderError(f'Ошибка получения статуса заказа AutoTrade: {error}') from error
