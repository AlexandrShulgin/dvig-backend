from seller.models import Seller
from catalog.models import Product, normalize_product_sku


def upsert_supplier_product(
    *, product: Product | None, seller: Seller, catalog_brand, sku: str, product_defaults: dict
) -> tuple[Product, bool]:
    """Создаёт карточку или обновляет контент, сохраняя ручное разрешение на продажу

    Активность задаётся только при создании. Повторный поиск по ключу нужен,
    если другая карточка поставщика уже создала товар после пакетного resolve
    """
    created = False
    if product is None:
        product, created = Product.objects.get_or_create(
            seller=seller,
            brand=catalog_brand,
            sku_normalized=normalize_product_sku(sku),
            defaults={key: value for key, value in product_defaults.items() if key != 'brand'},
        )
    if not created:
        product.update_if_changed(data={key: value for key, value in product_defaults.items() if key != 'is_active'})
    return product, created
