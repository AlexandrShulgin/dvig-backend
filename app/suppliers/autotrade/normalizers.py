from suppliers.common.normalizers import normalize_product_name


normalize_part_name = normalize_product_name


def normalize_property_source_value(value: str | None) -> str:
    """Нормализует исходное значение свойства AutoTrade для поиска маппинга.

    Делегирует общей нормализации поставщиков, чтобы маппинги всех
    поставщиков использовали одинаковые правила.
    """

    from suppliers.common.normalizers import normalize_source_value

    return normalize_source_value(value)
