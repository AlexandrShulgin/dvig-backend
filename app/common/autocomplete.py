import json

from django.contrib.admin.views.autocomplete import AutocompleteJsonView


class DependentAutocompleteJsonView(AutocompleteJsonView):
    """Расширенный AutocompleteJsonView с поддержкой связанных полей

    Принимает дополнительный GET-параметр `forward` с JSON-словарём
    значений родительских полей и пробрасывает их в get_search_results
    через request.GET для фильтрации в ModelAdmin
    """

    def serialize_result(self, obj, to_field_name):
        result = super().serialize_result(obj, to_field_name)
        if hasattr(obj, 'autocomplete_label'):
            result['text'] = obj.autocomplete_label
        return result

    def get(self, request, *args, **kwargs):
        # Парсим forward до вызова process_request/get_queryset,
        # чтобы он был доступен в get_search_results через request.GET
        forward_raw = request.GET.get('forward', '{}')
        try:
            forward_data = json.loads(forward_raw)
        except json.JSONDecodeError:
            forward_data = {}

        # Мутируем request.GET для прозрачной передачи в ModelAdmin.get_search_results
        request.GET = request.GET.copy()
        for key, value in forward_data.items():
            request.GET[key] = value

        return super().get(request, *args, **kwargs)
