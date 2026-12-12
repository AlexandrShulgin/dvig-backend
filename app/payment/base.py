"""Тонкий интерфейс платёжных провайдеров.

Провайдер-классы существуют только для способов оплаты с API-автоматизацией
(сейчас - ЮKassa). Наличные, перевод на карту и терминал - это ручное
подтверждение через `OrderPayment.mark_paid_manually`, им провайдер не нужен.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderPaymentResult:
    """Результат создания платежа у провайдера"""

    provider_payment_id: str
    confirmation_url: str | None = None
    status: str = ''
    paid: bool = False


@dataclass(frozen=True)
class ProviderPaymentMethod:
    """Привязанный способ оплаты (карта), возвращённый провайдером.

    Бренд/продукт/эмитент передаются как «сырые» значения (код + название) —
    сервис сам разрешает их в справочные модели `CardBrand`/`CardProduct`/`CardIssuer`.
    """

    id: str
    saved: bool
    last4: str = ''
    expiry_month: int | None = None
    expiry_year: int | None = None
    first6: str = ''
    title: str = ''
    brand_code: str = ''
    brand_name: str = ''
    card_product_code: str = ''
    card_product_name: str = ''
    issuer_country: str = ''
    issuer_name: str = ''


@dataclass(frozen=True)
class ProviderRefundResult:
    """Результат создания возврата у провайдера"""

    provider_refund_id: str
    status: str  # pending | succeeded | canceled
    provider_payment_id: str | None = None
    amount: int | None = None


@dataclass(frozen=True)
class ProviderPaymentState:
    """Актуальное состояние платежа на стороне провайдера"""

    provider_payment_id: str
    status: str  # pending | succeeded | canceled
    paid: bool
    amount: int  # целые рубли
    metadata: dict | None = None
    payment_method: ProviderPaymentMethod | None = None
    confirmation_url: str | None = None


class PaymentProviderError(Exception):
    """Ошибка взаимодействия с платёжным провайдером"""


class PaymentProviderNotConfiguredError(PaymentProviderError):
    """Провайдер не настроен (нет учётных данных)"""


class BasePaymentProvider:
    """Базовый класс платёжного провайдера"""

    code: str = ''

    @property
    def is_configured(self) -> bool:
        return False

    def create_payment(
        self,
        payment,
        *,
        return_url: str | None = None,
        save_payment_method: bool = False,
        receipt_items: list[dict] | None = None,
    ) -> ProviderPaymentResult:
        """Создаёт платёж у провайдера и возвращает ссылку на оплату.

        `save_payment_method=True` просит провайдера сохранить карту для
        последующих списаний (после успешной оплаты вернётся `payment_method`).
        `receipt_items` — готовые позиции фискального чека (для частичной оплаты,
        когда чек по всему заказу не подходит); если не передано — чек строится
        по позициям заказа.
        """

        raise NotImplementedError(f'{self.__class__.__name__}: создание платежа не реализовано')

    def fetch_payment(self, provider_payment_id: str) -> ProviderPaymentState:
        """Возвращает актуальное состояние платежа (используется для верификации webhook)"""

        raise NotImplementedError(f'{self.__class__.__name__}: получение состояния платежа не реализовано')

    def fetch_refund(self, provider_refund_id: str) -> ProviderRefundResult:
        raise NotImplementedError(f'{self.__class__.__name__}: получение состояния возврата не реализовано')

    def create_refund(self, payment, *, refund_amount: int, receipt_items: list[dict]) -> ProviderRefundResult:
        """Создаёт возврат у провайдера"""

        raise NotImplementedError(f'{self.__class__.__name__}: возврат не реализован')

    def charge_saved_card(
        self, payment, *, saved_card, amount: int, receipt_items: list[dict] | None = None
    ) -> ProviderPaymentResult:
        """Списывает платёж с привязанной карты (рекуррентный платёж)"""

        raise NotImplementedError(f'{self.__class__.__name__}: рекуррентное списание не реализовано')


def get_payment_provider(code: str) -> BasePaymentProvider:
    """Возвращает провайдера по коду `OrderPayment.provider`"""

    from .providers import YooKassaProvider

    providers: dict[str, type[BasePaymentProvider]] = {
        YooKassaProvider.code: YooKassaProvider,
    }

    provider_class = providers.get(code)
    if provider_class is None:
        raise PaymentProviderError(f'Для способа оплаты {code!r} нет автоматического провайдера')

    return provider_class()
