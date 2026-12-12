from django import template


register = template.Library()


@register.filter
def admin_readonly_contents(field):
    format_json = getattr(field.model_admin, 'format_readonly_json', None)
    if not field.is_json or format_json is None:
        return field.contents()

    db_field, _, value = field.resolved_field
    if db_field.name in field.model_admin.readonly_preprocess_fields:
        return field.contents()

    return format_json(value, db_field.encoder)
