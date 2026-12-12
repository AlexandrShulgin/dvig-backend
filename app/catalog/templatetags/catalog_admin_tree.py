from django.template import Library

from treebeard.mp_tree import MP_Node


register = Library()


@register.simple_tag
def tree_context(cl, request) -> list[dict]:
    """Постройте метаданные строк Treebeard без вызова get_parent() для каждой строки"""

    result_list: list = list(cl.result_list)

    if not issubclass(cl.model, MP_Node):
        return [
            {
                'node-id': str(obj.pk),
                'parent-id': obj.get_parent().pk if not obj.is_root() else 0,
                'level': obj.get_depth(),
                'has-children': int(not obj.is_leaf()),
                'can-change': int(cl.model_admin.has_change_permission(request, obj)),
            }
            for obj in result_list
        ]

    path_to_pk: dict = {obj.path: obj.pk for obj in result_list}
    parent_paths: set = {obj.path[: -obj.steplen] for obj in result_list if obj.depth > 1}
    missing_parent_paths: set = parent_paths - set(path_to_pk)

    if missing_parent_paths:
        path_to_pk.update(cl.model.objects.filter(path__in=missing_parent_paths).values_list('path', 'pk'))

    return [
        {
            'node-id': str(obj.pk),
            'parent-id': path_to_pk.get(obj.path[: -obj.steplen], 0) if obj.depth > 1 else 0,
            'level': obj.depth,
            'has-children': int(obj.numchild > 0),
            'can-change': int(cl.model_admin.has_change_permission(request, obj)),
        }
        for obj in result_list
    ]
