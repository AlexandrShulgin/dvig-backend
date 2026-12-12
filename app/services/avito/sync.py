from typing import Any

from time import sleep

from django.db import transaction
from django.utils.text import slugify

from .client import AvitoAutoloadDocsClient
from .models import AvitoField, AvitoCategory


AUTO_PARTS_CATEGORY_ID = 67027


def sync_avito_autoload_specs(*, only_auto_parts: bool = True) -> dict[str, int]:
    with AvitoAutoloadDocsClient() as client:
        categories = client.get_tree()
        with transaction.atomic():
            stats = {'categories': 0, 'fields': 0}
            seen_category_ids: set[int] = set()
            roots = _filter_auto_parts_roots(categories) if only_auto_parts else categories
            for node in roots:
                _sync_category_node(
                    node=node,
                    client=client,
                    parent=None,
                    parent_path=(),
                    seen_category_ids=seen_category_ids,
                    stats=stats,
                )
                sleep(2)

            if not only_auto_parts:
                AvitoCategory.objects.exclude(id__in=seen_category_ids).update(is_active=False)

        return stats


def _filter_auto_parts_roots(categories: list[dict[str, Any]]) -> list[dict[str, Any]]:
    auto_parts = _find_category_node(categories, AUTO_PARTS_CATEGORY_ID)
    return [auto_parts] if auto_parts else []


def _find_category_node(nodes: list[dict[str, Any]], category_id: int) -> dict[str, Any] | None:
    for node in nodes:
        if node['id'] == category_id:
            return node
        if found := _find_category_node(node.get('nested') or [], category_id):
            return found
    return None


def _sync_category_node(
    *,
    node: dict[str, Any],
    client: AvitoAutoloadDocsClient,
    parent: AvitoCategory | None,
    parent_path: tuple[str, ...],
    seen_category_ids: set[int],
    stats: dict[str, int],
) -> AvitoCategory:
    category_id = node['id']
    seen_category_ids.add(category_id)
    full_path = (*parent_path, node['name'])
    data = {
        'id': category_id,
        'name': node['name'],
        'slug': slugify(node['name']) or str(category_id),
        'full_name': ' / '.join(full_path),
        'show_fields': bool(node.get('show_fields')),
        'is_support_rus_label': bool(node.get('is_support_rus_label')),
        'raw_data': node,
        'is_active': True,
    }

    category = AvitoCategory.objects.filter(id=category_id).first()
    if category:
        category.update_if_changed(data)
    elif parent:
        category = parent.add_child(**data)
    else:
        category = AvitoCategory.add_root(**data)
    stats['categories'] += 1

    if category.show_fields:
        stats['fields'] += _sync_category_fields(category=category, payload=client.get_category_fields(category_id))

    for child in node.get('nested') or []:
        _sync_category_node(
            node=child,
            client=client,
            parent=category,
            parent_path=full_path,
            seen_category_ids=seen_category_ids,
            stats=stats,
        )
        sleep(2)

    return category


def _sync_category_fields(*, category: AvitoCategory, payload: dict[str, Any]) -> int:
    seen: set[tuple[int | None, str]] = set()
    count = 0

    for group in payload.get('field_groups') or []:
        for field in group.get('fields') or []:
            count += _sync_field(category=category, parent=None, field=field, seen=seen)

    for field in AvitoField.objects.filter(category=category):
        if (field.parent_id, field.tag) not in seen:
            field.update_if_changed({'is_active': False})

    return count


def _sync_field(
    *,
    category: AvitoCategory,
    parent: AvitoField | None,
    field: dict[str, Any],
    seen: set[tuple[int | None, str]],
) -> int:
    tag = field['tag']
    seen.add((parent.id if parent else None, tag))
    data = {
        'category': category,
        'parent': parent,
        'tag': tag,
        'label': field.get('label') or '',
        'field_type': field.get('type') or '',
        'is_required': bool(field.get('required')),
        'values': field.get('values') or [],
        'values_link': field.get('values_link') or '',
        'values_range': field.get('values_range') or {},
        'dependency': field.get('dependency') or [],
        'raw_data': field,
        'is_active': True,
    }
    obj, _ = AvitoField.objects.update_or_create(
        category=category,
        parent=parent,
        tag=tag,
        defaults=data,
    )

    count = 1
    for child in field.get('children') or []:
        count += _sync_field(category=category, parent=obj, field=child, seen=seen)
    return count
