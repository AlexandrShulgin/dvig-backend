from django.apps import apps
from django.urls import reverse


def get_linked_supplier_products(request, admin_site, product_id: int) -> list[dict]:
    """Собирает доступные сотруднику карточки из catalog_product_source приложений поставщиков"""

    rows: list[dict] = []
    for app_config in apps.get_app_configs():
        source = getattr(app_config, 'catalog_product_source', None)
        if not app_config.name.startswith('suppliers.') or source is None:
            continue
        model_name, code_field = source
        model = app_config.get_model(model_name)
        if not admin_site.is_registered(model):
            continue
        supplier_admin = admin_site.get_model_admin(model)
        if not supplier_admin.has_view_or_change_permission(request):
            continue

        queryset = model.objects.filter(product_id=product_id).only('name', code_field, 'is_active').order_by('pk')
        change_view = f'admin:{model._meta.app_label}_{model._meta.model_name}_change'
        rows.extend(
            {
                'supplier': app_config.verbose_name,
                'code': getattr(item, code_field),
                'name': item.name,
                'is_active': item.is_active,
                'url': reverse(change_view, args=(item.pk,), current_app=admin_site.name),
            }
            for item in queryset
            if supplier_admin.has_view_or_change_permission(request, item)
        )
    return rows
