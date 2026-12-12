from ninja import Schema


class PaymentCreateInput(Schema):
    """Параметры создания онлайн-платежа по заказу"""

    return_url: str | None = None
    save_payment_method: bool = False  # согласие покупателя на привязку карты


class PaymentCreateOutput(Schema):
    """Созданный платёж и ссылка для перехода на оплату"""

    payment_id: int
    status: str
    amount: int
    confirmation_url: str | None = None


class SavedCardSchema(Schema):
    """Сохранённая банковская карта пользователя"""

    id: int
    provider: str
    card_type: str  # код бренда (обратная совместимость), напр. 'mir'
    card_type_display: str  # человекочитаемый бренд, напр. 'Мир'
    last4: str
    title: str
    bank_name: str | None = None
    card_product: str | None = None
    expires_month: int
    expires_year: int
    is_default: bool

    @staticmethod
    def resolve_bank_name(obj) -> str | None:
        return obj.issuer.name if obj.issuer_id else None

    @staticmethod
    def resolve_card_product(obj) -> str | None:
        return obj.product.name if obj.product_id else None
