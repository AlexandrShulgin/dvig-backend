from dataclasses import field, dataclass

from catalog.models import Product, Category, PartType, CategoryAttribute


@dataclass
class RemapResult:
    products_moved: int = 0
    part_types_moved: int = 0
    attributes_moved: int = 0
    supplier_part_types_moved: int = 0
    errors: list[str] = field(default_factory=list)


def remap_category(old_category: Category, new_category: Category) -> RemapResult:
    """Переносит все связи со старой категории на новую"""

    result = RemapResult()

    # Товары
    count: int = Product.objects.filter(category=old_category).update(category=new_category)
    result.products_moved = count

    # Типы запчастей
    count: int = PartType.objects.filter(category=old_category).update(category=new_category)
    result.part_types_moved = count

    # Атрибуты категорий
    count: int = CategoryAttribute.objects.filter(category=old_category).update(category=new_category)
    result.attributes_moved = count

    return result


def remap_part_type(old_pt: PartType, new_pt: PartType) -> RemapResult:
    """Переносит все связи со старого типа запчастей на новый.
    Также синхронизирует category у товаров с категорией нового типа.
    Supplier-модели тоже переносятся в новый тип — чтобы не ломать публикации.
    """

    result = RemapResult()

    # Товары: обновляем и part_type, и category (должны совпадать по clean())
    count: int = Product.objects.filter(part_type=old_pt).update(
        part_type=new_pt,
        category=new_pt.category,
    )
    result.products_moved = count

    # Типы запчастей поставщиков — тоже в новый тип
    supplier_count: int = _remap_supplier_part_types(old_pt, new_pt)
    result.supplier_part_types_moved = supplier_count

    return result


def _remap_supplier_part_types(old_pt: PartType, new_pt: PartType) -> int:
    """Переносит part_type_id у supplier-моделей на новый PartType"""

    total: int = 0
    for related in PartType._meta.related_objects:
        if related.related_model == Product:
            continue
        if related.many_to_many:
            continue
        field_name: str = related.field.name
        count: int = related.related_model.objects.filter(**{field_name: old_pt}).update(**{field_name: new_pt})
        total += count

    return total
